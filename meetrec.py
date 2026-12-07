#!/usr/bin/env python3
"""meetrec — автозапись ВКС TrueConf → Nextcloud → реестр. Без LLM.

Команды:
  setup                      один раз: профиль, коллекция и сцена OBS
  join <ссылка> [--title T] [--until HH:MM]
                             зайти в ВКС через приложение, писать до конца ВКС, загрузить
  record [--title T]         записать ВКС, в которой я уже сижу (или в которую сейчас зайду)
  stop                       остановить текущую запись (загрузка пойдёт сама)
  upload <файл> [--title T] [--start ISO]   вручную загрузить файл и внести в реестр
  retry                      повторить неудачные загрузки
  rebuild-registry           собрать реестр по всем папкам в Nextcloud (с существующими ссылками)
  schedule                   (launchd, раз в минуту) календарь → join; повтор неудачных загрузок
  status                     что происходит сейчас
  test-nextcloud             проверить доступ к Nextcloud

Секреты берутся из vault. Пароль OBS websocket читается из конфига OBS.
"""
import argparse, base64, csv, datetime as dt, html, json, logging, os, re, signal, ssl, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request, uuid
from pathlib import Path
from xml.etree import ElementTree

logging.getLogger("obsws_python").setLevel(logging.CRITICAL)

HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
WIN = sys.platform == "win32"
CFG_TEMPLATE = "windows-config.json" if WIN else ("config.json" if (HERE / "config.json").exists() else "config.example.json")
CFG = json.loads((HERE / CFG_TEMPLATE).read_text(encoding="utf-8"))
if WIN:
    STATE_DIR = Path(os.environ["LOCALAPPDATA"]) / "Meetrec"
    LOG = STATE_DIR / "meetrec.log"
    settings = STATE_DIR / "settings.json"
    if settings.exists():
        CFG.update(json.loads(settings.read_text(encoding="utf-8-sig")))
    for key in ("trueconf_logs", "local_dir", "registry_local"):
        CFG[key] = os.path.expandvars(CFG[key])
    if not CFG.get("local_dir"):
        CFG["local_dir"] = str(STATE_DIR / "Recordings")
    CFG["registry_local"] = str(Path(CFG["local_dir"]) / "реестр.csv")
else:
    STATE_DIR = Path.home() / "Library/Application Support/Meetrec macOS"
    LOG = Path.home() / "Library/Logs/meetrec-macos.log"
    LOG.parent.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    settings = STATE_DIR / "settings.json"
    if settings.exists():
        try:
            CFG.update(json.loads(settings.read_text(encoding="utf-8-sig")))
        except (OSError, ValueError):
            pass
    if not CFG.get("local_dir"):
        CFG["local_dir"] = "~/Movies/Meetrec"
    CFG["registry_local"] = str(Path(os.path.expanduser(CFG["local_dir"])) / "реестр.csv")
STATE_DIR.mkdir(parents=True, exist_ok=True)
LOCK = STATE_DIR / "recording.lock"
STOP_FLAG = STATE_DIR / "stop.flag"
SCHED_STATE = STATE_DIR / "scheduled.json"
CURRENT = STATE_DIR / "current.json"   # что происходит сейчас (читает menu bar)
LAST = STATE_DIR / "last.json"         # итог последней записи
VAULT = str(Path.home() / ".local/bin/vault")
X = lambda p: Path(os.path.expanduser(p))
MIC_SOURCE = "Мой микрофон"

try:
    import certifi
    SSL = ssl.create_default_context() if WIN else ssl.create_default_context(cafile=certifi.where())
except Exception:
    SSL = ssl.create_default_context()


# ───────────────────────── утилиты ─────────────────────────
def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    if sys.stdout is not None and sys.stdout.isatty():
        print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def notify(text, title="Запись Meetrec", sound=None):
    t = text.replace('"', "'")
    s = f' sound name "{sound}"' if sound else ""
    subprocess.run(["osascript", "-e", f'display notification "{t}" with title "{title}"{s}'], capture_output=True)


def vault(key):
    """Через тот же Python, что и скрипт: из launchd системный python3 не запускает vault."""
    if not key or not Path(VAULT).is_file():
        return None
    r = subprocess.run([sys.executable, VAULT, "get", key], capture_output=True, text=True)
    return r.stdout.strip() or None


def safe_name(s, n=90):
    s = re.sub(r'[\\/:*?"<>|#%\n\r\t]+', " ", s or "").strip()
    return re.sub(r"\s+", " ", s)[:n].strip(" .") or "Встреча"


def app_running(bundle):
    r = subprocess.run(["osascript", "-e", f'application id "{bundle}" is running'], capture_output=True, text=True)
    return r.stdout.strip() == "true"


def set_phase(phase, **kw):
    d = json.loads(CURRENT.read_text(encoding="utf-8")) if CURRENT.exists() else {}
    d.update(kw, phase=phase, pid=os.getpid(), updated=dt.datetime.now().isoformat())
    temp = CURRENT.with_suffix(".tmp")
    temp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    temp.replace(CURRENT)


# ───────────────────────── TrueConf ─────────────────────────
TC_JOIN = ("Commiting conference success JOIN", "FSMState changed 4 -> 5")
TC_END = ("qOnConferenceDeleted", "Conference DELETE received", "FSMState changed 5 -> 4")
RE_DEV = re.compile(r"sendDeviceStatus .*AudioPaused: (\d).*VideoPaused: (\d)")
RE_CONFNAME = re.compile(r"conferenceName = ([^,]+),")


class TCState:
    """Читает лог TrueConf инкрементально: в ВКС ли я, включены ли микрофон и камера, название ВКС."""

    def __init__(self):
        self.dir = X(CFG["trueconf_logs"])
        self.path, self.fh = None, None
        self.in_conf, self.mic_on, self.cam_on, self.conf_name = False, False, False, ""
        self.joined_at = None

    def _newest(self):
        files = sorted(self.dir.glob("*.log"), key=lambda p: p.stat().st_mtime) if self.dir.exists() else []
        return files[-1] if files else None

    def update(self):
        # macOS защищает папку TrueConf: без разрешения не долбим систему запросами — пауза 60 с
        if time.time() < getattr(self, "_denied_until", 0):
            return self
        try:
            return self._update()
        except PermissionError:
            self.denied, self._denied_until = True, time.time() + 60
            return self

    def _update(self):
        self.denied = False
        scan_interval = 2 if WIN else 30
        if not self.path or time.time() - getattr(self, "_glob_at", 0) > scan_interval:
            self._glob_at = time.time()
            p = self._newest()
        else:
            p = self.path
        if p and (p != self.path or (WIN and self.fh and p.is_file() and p.stat().st_size < self.fh.tell())):
            # A freshly launched client may rotate or truncate its log.
            if self.fh:
                self.fh.close()
            self.path, self.fh = p, p.open("r", encoding="utf-8", errors="replace")
            self.in_conf, self.mic_on, self.cam_on = False, False, False
            if WIN:
                self.conf_name, self.joined_at = "", None
        if not self.fh:
            return self
        for line in self.fh.readlines():
            if any(k in line for k in TC_JOIN):
                if not self.in_conf:
                    self.joined_at = dt.datetime.now()
                self.in_conf = True
            elif any(k in line for k in TC_END):
                self.in_conf, self.mic_on, self.cam_on = False, False, False
            elif "sendDeviceStatus" in line:
                m = RE_DEV.search(line)
                if m:
                    self.mic_on, self.cam_on = m.group(1) == "0", m.group(2) == "0"
            elif "conferenceName = " in line:
                m = RE_CONFNAME.search(line)
                if m:
                    self.conf_name = m.group(1).strip()
        if self.in_conf and time.time() - getattr(self, "_chk", 0) > 10:  # раз в 10 с: не закрыт ли TrueConf
            self._chk = time.time()
            if not app_running(CFG["trueconf_bundle"]):
                self.in_conf = self.mic_on = self.cam_on = False
        return self



TM_LOG = X("~/Library/Application Support/Yandex.Telemost/log/bridge.log")
RE_TM = re.compile(r"Post message to web: '(\{.*\})' context")


class TMState:
    """Яндекс Телемост (приложение): события встречи из bridge.log — вход, название, микрофон/камера, выход."""

    def __init__(self):
        self.fh, self.ino = None, None
        self.in_conf, self.mic_on, self.cam_on, self.conf_name, self.meeting_id = False, False, False, "", ""
        self.joined_at, self.denied = None, False

    def log_path(self):
        return TM_LOG

    def update(self):
        tm_log = self.log_path()
        try:
            st = tm_log.stat()
        except FileNotFoundError:
            return self
        if self.fh is None or st.st_ino != self.ino or tm_log != Path(self.fh.name) or st.st_size < self.fh.tell():  # первый запуск или лог пересоздан
            if self.fh:
                self.fh.close()
            self.fh, self.ino = tm_log.open("r", encoding="utf-8", errors="replace"), st.st_ino
            self.in_conf = self.mic_on = self.cam_on = False
            self.fh.seek(max(0, st.st_size - 3_000_000))  # текущее состояние — по хвосту лога
        for line in self.fh.readlines():
            if "Post message to web" not in line or "handle" not in line:
                continue
            m = RE_TM.search(line)
            if not m:
                continue
            try:
                d = json.loads(m.group(1))["data"]
            except Exception:
                continue
            meth, pl = d.get("method"), d.get("payload") or {}
            if meth == "handleMeetingConnect":
                if not self.in_conf:
                    self.joined_at = dt.datetime.now()
                self.in_conf, self.meeting_id = True, pl.get("meetingId", "")
                self.mic_on = self.cam_on = False
            elif meth == "handleMeetingDisconnect":
                self.in_conf = self.mic_on = self.cam_on = False
                self.conf_name = ""  # название следующей встречи придёт заново (handleMeetingInfo)
            elif meth == "handleMeetingInfo":
                self.conf_name = pl.get("meetingName") or self.conf_name
            elif meth == "handleMute":  # value = «выключено»
                on = not pl.get("value", True)
                if pl.get("type") == "audio":
                    self.mic_on = on
                elif pl.get("type") == "video":
                    self.cam_on = on
        if self.in_conf and time.time() - getattr(self, "_chk", 0) > 10:
            self._chk = time.time()
            if not app_running(PLATFORMS["telemost"]["bundle"]):
                self.in_conf = self.mic_on = self.cam_on = False
        return self


PLATFORMS = {
    "trueconf": {"name": "TrueConf", "state": TCState, "owners": ("TrueConf",), "bundle": CFG["trueconf_bundle"],
                 "audio": [CFG["trueconf_bundle"]], "scene": CFG["obs_scene"], "win_src": "TrueConf — окно",
                 "win_hint": ("Конференц", "onference")},
    "telemost": {"name": "Телемост", "state": TMState, "owners": ("Telemost", "Телемост"),
                 "bundle": "ru.yandex.desktop.telemost",
                 # звук встречи играет встроенный Chromium (QtWebEngineProcess) — пишем оба, звучит только один
                 "audio": ["ru.yandex.desktop.telemost", "org.qt-project.Qt.QtWebEngineProcess"],
                 "scene": "Телемост", "win_src": "Телемост — окно", "win_hint": ("Встреча", "встреча", "Meeting")},
}


def platform_of_url(url):
    return "telemost" if "telemost" in (url or "").lower() else "trueconf"


def platform_states():
    return {k: v["state"]() for k, v in PLATFORMS.items()}


def window_id(pk, extra_hint=""):
    """Самое большое обычное окно приложения встречи (окно самой встречи — приоритетнее)."""
    import Quartz
    pf, best, area = PLATFORMS[pk], None, 0
    hints = tuple(h for h in (*pf["win_hint"], extra_hint) if h)
    for w in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID) or []:
        owner = str(w.get("kCGWindowOwnerName"))
        if not any(o in owner for o in pf["owners"]) or w.get("kCGWindowLayer") != 0:
            continue
        b = w.get("kCGWindowBounds") or {}
        if b.get("Height", 0) < 300:
            continue
        a, name = b.get("Width", 0) * b.get("Height", 0), str(w.get("kCGWindowName") or "")
        if any(h in name for h in hints):
            a *= 10
        if a > area:
            best, area = int(w["kCGWindowNumber"]), a
    return best


def tc_window_id():
    return window_id("trueconf")


def resolve_deeplink(url):
    """https://host/c/<id> → trueconf:\\c\\<id>@server#vcs&...&password=<гостевой токен> (со страницы входа)."""
    if url.startswith("trueconf:"):
        return url, None
    parsed = urllib.parse.urlsplit(url)
    valid = (parsed.scheme == "https" and re.fullmatch(r"/c/[0-9A-Za-z]+/?", parsed.path)) if WIN else (
        re.match(r"https?://\S+/c/[0-9A-Za-z]+/?$", url))
    if not valid:
        raise RuntimeError(f"не похоже на ссылку ВКС https://сервер/c/<id>: «{url[:80]}»")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh)"})
    try:
        page = urllib.request.urlopen(req, timeout=20, context=SSL).read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise RuntimeError(f"ВКС не найдена (404): {url}. Проверь ссылку. Если уже в ВКС — «Записать текущую ВКС»")
        raise RuntimeError(f"страница ВКС вернула {e.code}")
    except Exception as e:
        raise RuntimeError(f"не открывается страница ВКС: {e}")
    links = [html.unescape(m) for m in re.findall(r'(trueconf:[^"\'<> ]+)', page)]
    links = [l for l in links if "\\c\\" in l] or links
    if not links:
        raise RuntimeError("на странице ВКС нет ссылки trueconf:")
    m = re.search(r"[&?]topic=([^&]+)", links[0])
    return links[0], (urllib.parse.unquote(m.group(1)) if m else None)


def conf_id_from(url):
    m = re.search(r"/c/([0-9A-Za-z]+)|\\c\\([0-9A-Za-z]+)", url or "")
    return (m.group(1) or m.group(2)) if m else ""


def _old_tc_window_id():
    """(устарело) Самое большое обычное окно TrueConf."""
    import Quartz
    best, area = None, 0
    for w in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID) or []:
        if "TrueConf" not in str(w.get("kCGWindowOwnerName")) or w.get("kCGWindowLayer") != 0:
            continue
        b = w.get("kCGWindowBounds") or {}
        a = b.get("Width", 0) * b.get("Height", 0)
        name = str(w.get("kCGWindowName") or "")
        if b.get("Height", 0) < 300:
            continue
        if "Конференц" in name or "onference" in name:
            a *= 10  # окно конференции приоритетнее главного
        if a > area:
            best, area = int(w["kCGWindowNumber"]), a
    return best


def tc_hangup():
    subprocess.run(["osascript", "-e", f'tell application "{CFG["trueconf_app"]}" to quit'], capture_output=True)


# ───────────────────────── OBS ─────────────────────────
OBS_STARTED_BY_US = False


def obs_client():
    global OBS_STARTED_BY_US
    import obsws_python as obs
    oc = json.loads(X("~/Library/Application Support/obs-studio/plugin_config/obs-websocket/config.json").read_text())
    for attempt in range(80):
        try:
            return obs.ReqClient(host="localhost", port=oc["server_port"], password=oc["server_password"], timeout=10)
        except Exception:
            if attempt == 0:
                log("OBS не запущен — запускаю свернутым")
                # OBS спрашивает «безопасный режим?», если прошлый выход был не штатным — убираем эти метки
                for f in X("~/Library/Application Support/obs-studio/.sentinel").glob("run_*"):
                    f.unlink(missing_ok=True)
                OBS_STARTED_BY_US = True
                subprocess.run(["open", "-g", "-a", "OBS", "--args", "--minimize-to-tray", "--disable-shutdown-check",
                                "--collection", CFG["obs_collection"], "--profile", CFG["obs_profile"]])
            time.sleep(1.5)
    raise RuntimeError("нет связи с OBS websocket")


def obs_quit_if_ours(force=False):
    """OBS остаётся работать свёрнутым: выход через AppleScript он считает аварийным."""
    if force and OBS_STARTED_BY_US:
        subprocess.run(["osascript", "-e", 'tell application "OBS" to quit'], capture_output=True)


def obs_prepare(c, pk="trueconf"):
    if c.send("GetSceneCollectionList").current_scene_collection_name != CFG["obs_collection"]:
        c.send("SetCurrentSceneCollection", {"sceneCollectionName": CFG["obs_collection"]})
        time.sleep(2)
    if c.send("GetProfileList").current_profile_name != CFG["obs_profile"]:
        c.send("SetCurrentProfile", {"profileName": CFG["obs_profile"]})
        time.sleep(1)
    obs_ensure_scene(c, pk)
    c.send("SetCurrentProgramScene", {"sceneName": PLATFORMS[pk]["scene"]})
    X(CFG["local_dir"]).mkdir(parents=True, exist_ok=True)
    c.send("SetRecordDirectory", {"recordDirectory": str(X(CFG["local_dir"]))})


def obs_ensure_scene(c, pk):
    """Сцена платформы: окно + звук приложения + мой микрофон. Создаётся при первом использовании."""
    pf = PLATFORMS[pk]
    if pf["scene"] not in [x["sceneName"] for x in c.get_scene_list().scenes]:
        c.send("CreateScene", {"sceneName": pf["scene"]})
    inputs = {i["inputName"] for i in c.send("GetInputList").inputs}
    for n, bundle in enumerate(pf["audio"], 1):
        name = f"{pf['name']} — звук" + ("" if n == 1 else f" {n}")
        if name not in inputs:
            c.send("CreateInput", {"sceneName": pf["scene"], "inputName": name, "inputKind": "sck_audio_capture",
                                   "inputSettings": {"type": 1, "application": bundle}, "sceneItemEnabled": True})
            c.send("SetInputAudioMonitorType", {"inputName": name, "monitorType": "OBS_MONITORING_TYPE_NONE"})
    items = [x["sourceName"] for x in c.send("GetSceneItemList", {"sceneName": pf["scene"]}).scene_items]
    if MIC_SOURCE in inputs and MIC_SOURCE not in items:
        c.send("CreateSceneItem", {"sceneName": pf["scene"], "sourceName": MIC_SOURCE})


def audio_names(pk):
    pf = PLATFORMS[pk]
    return [f"{pf['name']} — звук" + ("" if n == 1 else f" {n}") for n in range(1, len(pf["audio"]) + 1)]


def obs_reset_audio(c, pk):
    """Пересоздать захват звука приложения: macOS отдаёт тишину, если при старте окна приложения не было на экране."""
    for name in audio_names(pk):
        try:
            c.send("RemoveInput", {"inputName": name})
        except Exception:
            pass
    time.sleep(0.5)
    obs_ensure_scene(c, pk)


def bring_to_screen(pk):
    """Вывести окно встречи на текущий рабочий стол (переключает на его стол), иначе macOS не даёт ни картинку, ни звук."""
    subprocess.run(["open", "-b", PLATFORMS[pk]["bundle"]], capture_output=True)
    time.sleep(2)


class AudioWatch:
    """Слушает уровни звука OBS: когда последний раз в записи был слышен звук встречи."""

    def __init__(self, names):
        import obsws_python as obs
        oc = json.loads(X("~/Library/Application Support/obs-studio/plugin_config/obs-websocket/config.json").read_text())
        self.names, self.last, self.ok = set(names), time.time(), False
        self.ev = obs.EventClient(host="localhost", port=oc["server_port"], password=oc["server_password"],
                                  subs=obs.Subs.INPUTVOLUMEMETERS)
        self.ev.callback.register(self.on_input_volume_meters)

    def on_input_volume_meters(self, data):
        for inp in getattr(data, "inputs", []) or []:
            if inp.get("inputName") in self.names:
                peak = max((ch[1] for ch in (inp.get("inputLevelsMul") or []) if len(ch) > 1), default=0)
                if peak > 0.003:  # ≈ −50 дБ: кто-то говорит
                    self.last, self.ok = time.time(), True

    def silent_for(self):
        return time.time() - self.last

    def close(self):
        try:
            self.ev.disconnect()
        except Exception:
            pass


def obs_set_window(c, wid, pk="trueconf"):
    """Пересоздать источник окна: смена настроек не перезапускает захват, если он однажды не стартовал."""
    pf = PLATFORMS[pk]
    try:
        c.send("RemoveInput", {"inputName": pf["win_src"]})
        time.sleep(0.5)
    except Exception:
        pass
    c.send("CreateInput", {"sceneName": pf["scene"], "inputName": pf["win_src"], "inputKind": "screen_capture",
                           "inputSettings": {"type": 1, "window": wid, "show_cursor": False, "show_hidden_windows": True},
                           "sceneItemEnabled": True})
    c.send("SetInputMute", {"inputName": pf["win_src"], "inputMuted": True})  # звук — отдельным источником
    sid = c.send("GetSceneItemId", {"sceneName": pf["scene"], "sourceName": pf["win_src"]}).scene_item_id
    c.send("SetSceneItemIndex", {"sceneName": pf["scene"], "sceneItemId": sid, "sceneItemIndex": 0})
    c.send("SetSceneItemTransform", {"sceneName": pf["scene"], "sceneItemId": sid, "sceneItemTransform": {
        "boundsType": "OBS_BOUNDS_SCALE_INNER", "boundsWidth": 1920, "boundsHeight": 1080,
        "positionX": 0, "positionY": 0, "boundsAlignment": 0}})


def obs_window_size(c, pk="trueconf"):
    pf = PLATFORMS[pk]
    sid = c.send("GetSceneItemId", {"sceneName": pf["scene"], "sourceName": pf["win_src"]}).scene_item_id
    t = c.send("GetSceneItemTransform", {"sceneName": pf["scene"], "sceneItemId": sid}).scene_item_transform
    return t["sourceWidth"]


def window_onscreen(wid):
    import Quartz
    return any(w["kCGWindowNumber"] == wid for w in
               Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or [])


def obs_mic(c, on):
    try:
        c.send("SetInputMute", {"inputName": MIC_SOURCE, "inputMuted": not on})
    except Exception:
        pass


def cmd_setup(_a):
    c = obs_client()
    lst = c.send("GetSceneCollectionList")
    cols = getattr(lst, "scene_collections", None) or getattr(lst, "scene_collection_names", [])
    if CFG["obs_collection"] not in cols:
        c.send("CreateSceneCollection", {"sceneCollectionName": CFG["obs_collection"]})
        time.sleep(3)
    if CFG["obs_profile"] not in c.send("GetProfileList").profiles:
        c.send("CreateProfile", {"profileName": CFG["obs_profile"]})
        time.sleep(1)
    obs_prepare(c)
    for cat, name, val in [("Output", "Mode", "Simple"), ("SimpleOutput", "RecQuality", "Small"),
                           ("SimpleOutput", "RecFormat2", "fragmented_mp4"),
                           ("SimpleOutput", "FilePath", str(X(CFG["local_dir"]))),
                           ("Output", "FilenameFormatting", "%CCYY-%MM-%DD %hh-%mm-%ss")]:
        c.send("SetProfileParameter", {"parameterCategory": cat, "parameterName": name, "parameterValue": val})
    c.send("SetVideoSettings", {"fpsNumerator": CFG["obs_fps"], "fpsDenominator": 1,
                                "baseWidth": 1920, "baseHeight": 1080, "outputWidth": 1280, "outputHeight": 720})
    if CFG["obs_scene"] not in [s["sceneName"] for s in c.get_scene_list().scenes]:
        c.send("CreateScene", {"sceneName": CFG["obs_scene"]})
    existing = {i["inputName"] for i in c.send("GetInputList").inputs}

    def add(name, kind, settings):
        if name in existing:
            c.send("SetInputSettings", {"inputName": name, "inputSettings": settings, "overlay": True})
        else:
            c.send("CreateInput", {"sceneName": CFG["obs_scene"], "inputName": name, "inputKind": kind,
                                   "inputSettings": settings, "sceneItemEnabled": True})

    # видео: только окно конференции TrueConf (окно подставляется при старте записи)
    add("TrueConf — окно", "screen_capture", {"type": 1, "show_cursor": False})
    # звук собеседников: только приложение TrueConf (другие созвоны и системные звуки не попадают)
    add("TrueConf — звук", "sck_audio_capture", {"type": 1, "application": CFG["trueconf_bundle"]})
    # мой микрофон: по умолчанию выключен, включается, только когда я включил микрофон в TrueConf
    for old in ("Микрофон",):
        if old in existing:
            c.send("RemoveInput", {"inputName": old})
    add(MIC_SOURCE, "coreaudio_input_capture", {"device_id": "default"})
    obs_mic(c, False)
    for inp in c.send("GetInputList").inputs:  # никакого прослушивания → никакого эха
        try:
            c.send("SetInputAudioMonitorType", {"inputName": inp["inputName"], "monitorType": "OBS_MONITORING_TYPE_NONE"})
        except Exception:
            pass
    sp = c.send("GetSpecialInputs")
    for name in (sp.desktop1, sp.desktop2, sp.mic1, sp.mic2, sp.mic3, sp.mic4):
        if name:
            c.send("SetInputMute", {"inputName": name, "inputMuted": True})
    sid = c.send("GetSceneItemId", {"sceneName": CFG["obs_scene"], "sourceName": "TrueConf — окно"}).scene_item_id
    c.send("SetSceneItemTransform", {"sceneName": CFG["obs_scene"], "sceneItemId": sid, "sceneItemTransform": {
        "boundsType": "OBS_BOUNDS_SCALE_INNER", "boundsWidth": 1920, "boundsHeight": 1080,
        "positionX": 0, "positionY": 0, "boundsAlignment": 0}})
    log("OBS настроен: окно TrueConf на весь кадр, звук только TrueConf, мой микрофон — по состоянию в TrueConf")
    obs_quit_if_ours()


# ───────────────────────── Nextcloud ─────────────────────────
class NC:
    def __init__(self):
        self.base = CFG["nextcloud_url"].rstrip("/")
        if not self.base.startswith("https://") or not CFG["nextcloud_root"].strip("/"):
            raise RuntimeError("Укажите URL и папку Nextcloud в настройках")
        self.user, pw = vault(CFG["nextcloud_user_key"]), vault(CFG["nextcloud_pass_key"])
        if not self.user or not pw:
            raise RuntimeError("Не настроены логин и пароль приложения Nextcloud" if WIN else
                               "нет логина/пароля Nextcloud в vault (nextcloud/user, nextcloud/app-password)")
        self.auth = "Basic " + base64.b64encode(f"{self.user}:{pw}".encode()).decode()
        self.dav = f"{self.base}/remote.php/dav/files/{urllib.parse.quote(self.user)}"

    def req(self, method, url, data=None, headers=None, ok=(200, 201, 204, 207)):
        h = {"Authorization": self.auth, "OCS-APIRequest": "true", **(headers or {})}
        last = None
        attempts = getattr(self, "request_attempts", 3)
        for attempt in range(attempts):
            try:
                r = urllib.request.Request(url, data=data, method=method, headers=h)
                timeout = getattr(self, "request_timeout", 900)
                with urllib.request.urlopen(r, timeout=timeout, context=SSL) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as e:
                if e.code in ok:
                    return e.code, e.read()
                if e.code < 500:
                    detail = "" if WIN else f" {e.read()[:200]!r}"
                    raise RuntimeError(f"Nextcloud {method} → {e.code}{detail}")
                last = f"{e.code}"
            except Exception as e:
                last = str(e)
            if attempt + 1 < attempts:
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"Nextcloud {method} не удалось: {last}")

    def path_url(self, path):
        return self.dav + "/" + "/".join(urllib.parse.quote(p) for p in path.strip("/").split("/"))

    def exists(self, path):
        st, _ = self.req("PROPFIND", self.path_url(path), headers={"Depth": "0"}, ok=(207, 404))
        return st == 207

    def mkdirs(self, path):
        cur = ""
        for part in path.strip("/").split("/"):
            cur = f"{cur}/{part}"
            self.req("MKCOL", self.path_url(cur), ok=(201, 405))

    def put_file(self, local, remote):
        size, chunk = local.stat().st_size, 50 * 1024 * 1024
        if size <= chunk:
            self.req("PUT", self.path_url(remote), data=local.read_bytes())
            return
        up = f"{self.base}/remote.php/dav/uploads/{urllib.parse.quote(self.user)}/meetrec-{uuid.uuid4().hex}"
        dest = {"Destination": self.path_url(remote), "OC-Total-Length": str(size)}
        self.req("MKCOL", up, headers=dest)
        with local.open("rb") as f:
            n = 1
            while b := f.read(chunk):
                self.req("PUT", f"{up}/{n:05d}", data=b, headers=dest)
                set_phase("uploading", progress=round(min(n * chunk, size) / size * 100))
                n += 1
        self.req("MOVE", f"{up}/.file", headers=dest)

    def put_bytes(self, data, remote):
        self.req("PUT", self.path_url(remote), data=data)

    def shares(self, path, subfiles=False):
        api = f"{self.base}/ocs/v2.php/apps/files_sharing/api/v1/shares"
        q = urllib.parse.urlencode({"path": "/" + path.strip("/"), "reshares": "false", "format": "json",
                                    "subfiles": "true" if subfiles else "false"})
        _, body = self.req("GET", f"{api}?{q}", ok=(200, 404))
        try:
            return json.loads(body)["ocs"]["data"] or []
        except Exception:
            return []

    def public_link(self, path):
        if not WIN:
            body = b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><oc:fileid/></d:prop></d:propfind>'
            _, response = self.req("PROPFIND", self.path_url(path), data=body,
                                   headers={"Depth": "0", "Content-Type": "application/xml"})
            file_id = ElementTree.fromstring(response).findtext(".//{http://owncloud.org/ns}fileid")
            if not file_id or not file_id.isdigit():
                raise RuntimeError("Nextcloud не вернул идентификатор файла")
            return f"{self.base}/f/{file_id}"
        for s in self.shares(path):
            if s.get("share_type") == 3:
                return s["url"]
        form = {"path": "/" + path.strip("/"), "shareType": 3, "permissions": 1}
        pw = vault(CFG.get("share_password_key"))
        if pw:
            form["password"] = pw
        if CFG.get("share_expire_days"):
            form["expireDate"] = (dt.date.today() + dt.timedelta(days=CFG["share_expire_days"])).isoformat()
        _, body = self.req("POST", f"{self.base}/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json",
                           data=urllib.parse.urlencode(form).encode(),
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
        return json.loads(body)["ocs"]["data"]["url"]

    def listdir(self, path):
        body = b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><d:resourcetype/><oc:size/><oc:fileid/></d:prop></d:propfind>'
        _, b = self.req("PROPFIND", self.path_url(path), data=body, headers={"Depth": "1", "Content-Type": "application/xml"})
        t = b.decode()
        out = []
        for resp in re.findall(r"<d:response>(.*?)</d:response>", t, re.S)[1:]:
            href = urllib.parse.unquote(re.search(r"<d:href>([^<]+)</d:href>", resp).group(1))
            out.append({"name": href.rstrip("/").rsplit("/", 1)[-1], "dir": "<d:collection/>" in resp,
                        "size": int((re.search(r"<oc:size>(\d+)</oc:size>", resp) or [0, 0])[1]),
                        "fileid": (re.search(r"<oc:fileid>(\d+)</oc:fileid>", resp) or [0, ""])[1]})
        return out

    def delete(self, path):
        self.req("DELETE", self.path_url(path), ok=(204, 404))


# ───────────────────────── реестр ─────────────────────────
REG_COLS = ["Дата", "Начало", "Конец", "Длительность, мин", "Тема", "Папка", "Публичная ссылка",
            "Размер, МБ", "ВКС (id)", "Статус", "Платформа", "Локальный файл"]
if WIN:
    REG_COLS.append("Выгрузка подтверждена")


def reg_load():
    p = X(CFG["registry_local"])
    if not p.exists():
        return []
    with p.open(encoding="utf-8-sig") as f:
        return [{c: r.get(c, "") for c in REG_COLS} for r in csv.DictReader(f, delimiter=";")]


def reg_sort_key(r):
    try:
        return dt.datetime.strptime(r["Дата"], "%d.%m.%Y").strftime("%Y%m%d") + (r.get("Начало") or "")
    except Exception:
        return "0"


def reg_save(rows):
    p = X(CFG["registry_local"])
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(rows, key=reg_sort_key, reverse=True)
    target = p.with_suffix(".tmp") if WIN else p
    with target.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(REG_COLS)
        for r in rows:
            w.writerow([r.get(c, "") for c in REG_COLS])
    if WIN:
        target.replace(p)
    return rows


def reg_upsert(row):
    rows = reg_load()
    key = row.get("Локальный файл") or row.get("Папка")
    rows = [r for r in rows if (r.get("Локальный файл") or r.get("Папка")) != key]
    rows.append(row)
    return reg_save(rows)


def reg_xlsx(rows):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from io import BytesIO
    wb = Workbook()
    ws = wb.active
    ws.title = "Записи встреч"
    cols = [c for c in REG_COLS if c not in {"Локальный файл", "Выгрузка подтверждена"}]
    ws.append(["Ссылка Nextcloud" if WIN and c == "Публичная ссылка" else c for c in cols])
    for c in ws[1]:
        c.font, c.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="305496")
    for r in rows:
        ws.append([r.get(c, "") for c in cols])
        link = r.get("Публичная ссылка")
        if link:
            cell = ws.cell(row=ws.max_row, column=cols.index("Публичная ссылка") + 1)
            cell.hyperlink, cell.font = link, Font(color="0563C1", underline="single")
    for i, wdt in enumerate([11, 7, 7, 9, 60, 40, 45, 10, 16, 14, 11], 1):
        ws.column_dimensions[chr(64 + i)].width = wdt
    ws.freeze_panes, ws.auto_filter.ref = "A2", ws.dimensions
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def reg_publish(nc, rows=None):
    rows = rows if rows is not None else reg_save(reg_load())
    if WIN:
        rows = [r for r in rows if r.get("Статус") == "загружено"]
    nc.put_bytes(reg_xlsx(rows), f"{CFG['nextcloud_root'].strip('/')}/{CFG['registry_remote_name']}")


def upload_and_register(path, title, start, end, conf_id="", platform="", *, local_only=False):
    path = Path(path)
    if LOCK.exists() and not local_only:
        set_phase("uploading", title=title, progress=0)
    start = start or dt.datetime.fromtimestamp(path.stat().st_mtime)
    end = end or dt.datetime.fromtimestamp(path.stat().st_mtime)
    root = CFG["nextcloud_root"].strip("/")
    folder_name = f"{start:%d.%m.%Y}"
    row = {"Дата": f"{start:%d.%m.%Y}", "Начало": f"{start:%H:%M}", "Конец": f"{end:%H:%M}",
           "Длительность, мин": round((end - start).total_seconds() / 60), "Тема": title or "",
           "Размер, МБ": round(path.stat().st_size / 1e6, 1), "ВКС (id)": conf_id, "Платформа": platform,
           "Локальный файл": str(path)}
    if local_only:
        row["Статус"] = "сохранено локально"
        reg_upsert(row)
        return True
    if WIN:
        row["Выгрузка подтверждена"] = "да"
        row["Статус"] = "ошибка: ожидает загрузки"
        reg_upsert(row)
    try:
        nc = NC()
        folder = f"{root}/{folder_name}"
        # The OBS basename is stable across Windows retries, even when CSV timestamps only store minutes.
        prefix = path.stem if WIN else f"{start:%H-%M}"
        fname = f"{prefix} {safe_name(title or 'Встреча', 70)}{path.suffix or '.mp4'}"
        if nc.exists(f"{folder}/{fname}"):
            log(f"уже загружено: {folder}/{fname}")
        else:
            nc.mkdirs(folder)
            log(f"Nextcloud: загружаю {folder}/{fname} ({row['Размер, МБ']} МБ)")
            nc.put_file(path, f"{folder}/{fname}")
        row["Папка"] = folder
        row["Публичная ссылка"] = nc.public_link(f"{folder}/{fname}")
        row["Статус"] = "загружено"
        reg_publish(nc, reg_upsert(row))
        if CFG.get("delete_local_after_upload"):
            path.unlink()
        log(f"Готово: {row['Публичная ссылка']}")
        LAST.write_text(json.dumps({"title": title, "link": row["Публичная ссылка"], "ok": True,
                                    "time": dt.datetime.now().isoformat()}, ensure_ascii=False), encoding="utf-8")
        copy_link(row["Публичная ссылка"])
        notify(f"Загружено: {title}" if WIN else f"Загружено, ссылка в буфере: {title}")
        return True
    except Exception as e:
        row["Статус"] = f"ошибка: {e}"[:200]
        row["Папка"] = row.get("Папка") or f"{root}/{folder_name}"
        reg_upsert(row)
        LAST.write_text(json.dumps({"title": title, "file": str(path), "ok": False, "error": str(e)[:200],
                                    "time": dt.datetime.now().isoformat()}, ensure_ascii=False), encoding="utf-8")
        log(f"ОШИБКА загрузки: {e}. Файл цел: {path}. Повторится автоматически")
        notify("Не загрузилось, повторю автоматически: " + str(e)[:80], sound="Basso")
        return False


def copy_link(link):
    subprocess.run(["pbcopy"], input=link.encode())


def retryable_upload(row):
    filename = row.get("Локальный файл")
    return (row.get("Статус", "").startswith("ошибка")
            and (not WIN or row.get("Выгрузка подтверждена") == "да")
            and bool(filename) and Path(filename).is_file())


def cmd_retry(_a):
    for r in reg_load():
        if retryable_upload(r):
            try:
                start = dt.datetime.strptime(f"{r['Дата']} {r['Начало']}", "%d.%m.%Y %H:%M")
                end = dt.datetime.strptime(f"{r['Дата']} {r['Конец']}", "%d.%m.%Y %H:%M")
            except Exception:
                start = end = None
            log(f"Повтор загрузки: {r['Тема']}")
            upload_and_register(r["Локальный файл"], r["Тема"], start, end, r.get("ВКС (id)", ""), r.get("Платформа", ""))


def cmd_rebuild_registry(_a):
    nc = NC()
    root = CFG["nextcloud_root"].strip("/")
    links = {}
    for s in nc.shares(root, subfiles=True):
        if s.get("share_type") == 3:
            links[s["path"].strip("/").rsplit("/", 1)[-1]] = s["url"]
    rows = {(r.get("Локальный файл") or r.get("Папка")): r for r in reg_load()}
    known_folders = {r.get("Папка") for r in rows.values()}
    n = 0
    for it in nc.listdir(root):
        if not it["dir"]:
            continue
        m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})(?:\s*-\s*(.*))?$", it["name"])
        folder = f"{root}/{it['name']}"
        if not m or folder in known_folders:
            continue
        rows[folder] = {"Дата": f"{m[1]}.{m[2]}.{m[3]}", "Тема": (m[4] or "").strip(), "Папка": folder,
                        "Публичная ссылка": links.get(it["name"], ""), "Размер, МБ": round(it["size"] / 1e6, 1),
                        "Статус": "архив"}
        n += 1
    saved = reg_save(list(rows.values()))
    reg_publish(nc, saved)
    print(f"Реестр: {len(saved)} строк (добавлено из Nextcloud: {n}). Файл в Nextcloud: {root}/{CFG['registry_remote_name']}")


# ───────────────────────── запись ─────────────────────────
def acquire_lock():
    if LOCK.exists():
        try:
            pid = int(LOCK.read_text().split()[0])
            os.kill(pid, 0)
            raise SystemExit(f"уже идёт запись (pid {pid})")
        except (ProcessLookupError, ValueError):
            pass
    LOCK.write_text(f"{os.getpid()} {dt.datetime.now().isoformat()}")
    STOP_FLAG.unlink(missing_ok=True)
    # не дать маку уснуть, пока идёт запись
    subprocess.Popen(["caffeinate", "-dims", "-w", str(os.getpid())])


def release_lock():
    for p in (LOCK, STOP_FLAG, CURRENT):
        p.unlink(missing_ok=True)


def record_session(tcs, title, conf_id, until=None, pk="trueconf"):
    pf = PLATFORMS[pk]
    c = obs_client()
    obs_prepare(c, pk)
    if c.send("GetRecordStatus").output_active:
        raise RuntimeError("OBS уже пишет что-то другое")
    wid = window_id(pk, tcs.conf_name)
    if wid and not window_onscreen(wid):
        log(f"окно {pf['name']} не на текущем рабочем столе — вывожу на экран")
        bring_to_screen(pk)
    obs_reset_audio(c, pk)
    if wid:
        obs_set_window(c, wid, pk)
    else:
        log(f"окно {pf['name']} не найдено — проверю позже")
    obs_mic(c, tcs.mic_on)
    try:
        aw = AudioWatch(audio_names(pk))
    except Exception as e:
        aw = None
        log(f"наблюдатель звука не запустился: {e}")
    c.start_record()
    start = dt.datetime.now()
    title = title or tcs.conf_name or "Встреча"
    log(f"● Запись начата ({pf['name']}): {title}")
    set_phase("recording", title=title, start=start.isoformat(), platform=pf["name"])
    notify(f"Идёт запись ({pf['name']}): {title}")
    hard_stop = start + dt.timedelta(hours=CFG["max_duration_hours"])
    reason, mic, tick, black_warned = None, tcs.mic_on, 0, False
    audio_resets, silent_warned = 0, False
    while not reason:
        time.sleep(2)
        tick += 1
        tcs.update()
        if tcs.mic_on != mic:  # мой голос пишем, только пока микрофон включён в приложении встречи
            mic = tcs.mic_on
            obs_mic(c, mic)
            log(f"микрофон в {pf['name']} {'ВКЛЮЧЁН' if mic else 'выключен'}")
        if not tcs.in_conf:
            reason = "встреча завершена"
        elif STOP_FLAG.exists():
            reason = "остановлено вручную"
        elif until and dt.datetime.now() >= until:
            reason = "время --until"
            if pk == "trueconf":
                tc_hangup()
        elif dt.datetime.now() >= hard_stop:
            reason = "превышена максимальная длительность"
        elif tick % 5 == 0:
            try:
                if not c.send("GetRecordStatus").output_active:
                    reason = "OBS прекратил запись"
            except Exception:
                reason = "OBS упал"
                continue
            try:  # звук: 2,5 мин тишины во встрече → переподключить захват; не помогло → громко предупредить
                if aw and aw.silent_for() > 150:
                    if audio_resets < 3:
                        audio_resets += 1
                        log(f"в записи тишина {int(aw.silent_for())} с — переподключаю захват звука ({audio_resets})")
                        if wid and not window_onscreen(wid):
                            notify(f"Окно {pf['name']} на другом рабочем столе — звук и видео могут не писаться. "
                                   "Перенеси окно на текущий стол", sound="Basso")
                        obs_reset_audio(c, pk)
                        aw.last = time.time()
                    elif not silent_warned:
                        silent_warned = True
                        notify("В ЗАПИСИ НЕТ ЗВУКА уже несколько минут. Проверь, что звук встречи не выключен "
                               "в самом приложении, и что окно встречи на текущем рабочем столе", sound="Basso")
                elif aw and aw.silent_for() < 5:
                    audio_resets, silent_warned = 0, False
            except Exception as e:
                log(f"проверка звука: {e}")
            try:  # окно: сменилось → переподключить; чёрный кадр → переподключить или предупредить
                new = window_id(pk, tcs.conf_name)
                if new and new != wid:
                    wid = new
                    obs_set_window(c, wid, pk)
                elif wid and obs_window_size(c, pk) == 0:
                    if window_onscreen(wid):
                        log("захват окна был чёрным — переподключаю")
                        obs_set_window(c, wid, pk)
                        black_warned = False
                    elif not black_warned:
                        black_warned = True
                        log(f"окно {pf['name']} на другом рабочем столе — видео чёрное")
                        notify(f"Окно {pf['name']} на другом рабочем столе — видео пишется ЧЁРНЫМ. "
                               "Перенеси окно на текущий стол, захват восстановится сам", sound="Basso")
            except Exception as e:
                log(f"проверка окна: {e}")
    if aw:
        log("звук в записи был" if aw.ok else "ВНИМАНИЕ: за всю запись звук встречи ни разу не был слышен")
        if not aw.ok:
            notify("В записи нет звука встречи — смотри лог", sound="Basso")
        aw.close()
    try:
        out = Path(c.stop_record().output_path)
    except Exception:
        files = sorted(X(CFG["local_dir"]).glob("*.mp4"), key=lambda p: p.stat().st_mtime)
        out = files[-1] if files else None
    end = dt.datetime.now()
    time.sleep(2)
    log(f"■ Запись остановлена ({reason}): {out}")
    if out and out.exists() and out.stat().st_size > 50_000:
        cloud_configured = bool(CFG["nextcloud_url"] and CFG["nextcloud_root"])
        upload_and_register(out, title, start, end, conf_id, pf["name"], local_only=not cloud_configured)
        if not cloud_configured:
            notify(f"Запись сохранена на Mac: {out.name}")
    else:
        notify("Запись пустая или не найдена — см. лог", sound="Basso")


def parse_until(s):
    if not s:
        return None
    if re.fullmatch(r"\d{1,2}:\d{2}", s):
        h, m = map(int, s.split(":"))
        t = dt.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
        return t if t > dt.datetime.now() else t + dt.timedelta(days=1)
    return dt.datetime.fromisoformat(s).replace(tzinfo=None)


def open_meeting(url, pk="trueconf"):
    args = ["-b", PLATFORMS[pk]["bundle"]] if pk == "telemost" else []
    subprocess.run(["open", *args, url])


def wait_for_conf(states, minutes, reopen=None):
    """Ждать входа во встречу в любой из платформ. Вернуть ключ платформы или None."""
    deadline, reopen_at = time.time() + minutes * 60, time.time() + 120
    while time.time() < deadline:
        for pk, st in states.items():
            if st.update().in_conf:
                return pk
        if STOP_FLAG.exists():
            return None
        if reopen and time.time() > reopen_at:
            open_meeting(reopen)
            reopen_at = time.time() + 120
        time.sleep(2)
    return None


def cmd_join(a):
    acquire_lock()
    try:
        url = a.url.strip()
        pk = platform_of_url(url)
        st = PLATFORMS[pk]["state"]().update()
        if pk == "telemost":
            conf_id = (re.search(r"/j/(\d+)", url) or [None, ""])[1]
            title = a.title or ""
            set_phase("joining", title=title or "Телемост")
            log(f"Захожу в Телемост {conf_id} «{title}»")
            open_meeting(url, pk)  # ссылку открывает приложение Телемост
            notify("Телемост открыт — нажми «Подключиться», запись начнётся сама")
            reopen = None
        else:
            conf_id = conf_id_from(url)
            try:
                deeplink, topic = resolve_deeplink(url)
            except RuntimeError as e:
                log(f"ОШИБКА: {e}")
                notify(str(e)[:150], sound="Basso")
                raise SystemExit(1)
            title = a.title or topic or ""
            if st.in_conf:
                log("уже в другой ВКС TrueConf — переключаюсь на новую")
            set_phase("joining", title=title or conf_id)
            log(f"Захожу в ВКС {conf_id} «{title}»")
            open_meeting(deeplink)
            if st.in_conf:
                time.sleep(8)
                st.update()
            reopen = deeplink
        if wait_for_conf({pk: st}, CFG["wait_join_minutes"], reopen=reopen) != pk:
            log("не удалось войти во встречу")
            notify("Вход во встречу не обнаружен. Зайди вручную и нажми «Записать текущую встречу»", sound="Basso")
            return
        record_session(st, title, conf_id, until=parse_until(a.until), pk=pk)
    finally:
        release_lock()


def cmd_record(a):
    acquire_lock()
    try:
        states = platform_states()
        if a.platform != "auto":
            states = {a.platform: states[a.platform]}
        pk = next((k for k, st in states.items() if st.update().in_conf), None)
        if not pk:
            set_phase("joining", title=a.title or "жду входа во встречу")
            notify("Жду, когда ты зайдёшь во встречу (TrueConf или Телемост) — запись начнётся сама")
            pk = wait_for_conf(states, CFG["wait_join_minutes"])
            if not pk:
                notify("Вход во встречу не обнаружен — запись не начата", sound="Basso")
                return
        st = states[pk]
        conf_id = getattr(st, "meeting_id", "").rsplit("/", 1)[-1]
        record_session(st, a.title, conf_id, until=parse_until(a.until), pk=pk)
    finally:
        release_lock()


def cmd_stop(_a):
    if not LOCK.exists():
        print("запись не идёт")
        return
    STOP_FLAG.write_text(dt.datetime.now().isoformat())
    print("остановка запрошена")


def cmd_upload(a):
    start = dt.datetime.fromisoformat(a.start) if a.start else None
    p = Path(os.path.expanduser(a.file))
    sys.exit(0 if upload_and_register(p, a.title or p.stem, start, None) else 1)


def cmd_status(_a):
    print("запись:", CURRENT.read_text() if CURRENT.exists() else "не идёт")
    for pk, st in platform_states().items():
        st.update()
        print(f"{PLATFORMS[pk]['name']}: во встрече={st.in_conf} микрофон={'ВКЛ' if st.mic_on else 'выкл'} "
              f"камера={'ВКЛ' if st.cam_on else 'выкл'} «{st.conf_name}»")
    print("лог:", LOG)


def cmd_test_nextcloud(_a):
    nc = NC()
    root = CFG["nextcloud_root"].strip("/")
    print(f"Nextcloud OK: {nc.user}; папка «{root}» {'есть' if nc.exists(root) else 'НЕ НАЙДЕНА'}")


# ───────────────────────── планировщик по календарю ─────────────────────────
TC_URL_RE = re.compile(r"(https?://[^\s\"'<>]*trueconf[^\s\"'<>]*/c/[0-9A-Za-z]+|trueconf:[^\s\"'<>]+"
                       r"|https?://telemost\.yandex\.ru/j/\d+|https?://telemost\.360\.yandex\.ru/j/\d+)", re.I)


def _calendars(refresh=True):
    raw = vault(CFG["ics_urls_key"]) if refresh else None
    urls = [u.strip() for u in (raw or "").splitlines() if u.strip()]
    for i, url in enumerate(urls):
        cache = STATE_DIR / f"cal{i}.ics"
        if not cache.exists() or time.time() - cache.stat().st_mtime > CFG["ics_cache_minutes"] * 60:
            try:
                cache.write_bytes(urllib.request.urlopen(url.replace("webcal://", "https://"), timeout=30, context=SSL).read())
            except Exception as e:
                log(f"календарь {i}: {type(e).__name__}" if WIN else f"календарь {i}: {e}")
    return sorted(STATE_DIR.glob("cal*.ics"))


def upcoming_events(hours=24, back_minutes=60):
    import icalendar, recurring_ical_events
    now = dt.datetime.now().astimezone()
    out = []
    for cache in sorted(STATE_DIR.glob("cal*.ics")):
        try:
            cal = icalendar.Calendar.from_ical(cache.read_bytes())
            evs = recurring_ical_events.of(cal).between(now - dt.timedelta(minutes=back_minutes), now + dt.timedelta(hours=hours))
        except Exception:
            continue
        for ev in evs:
            st = ev.get("DTSTART").dt
            if not isinstance(st, dt.datetime):
                continue
            st = st.astimezone() if st.tzinfo else st.replace(tzinfo=now.tzinfo)
            en = ev.get("DTEND").dt if ev.get("DTEND") else st + dt.timedelta(hours=1)
            en = en.astimezone() if getattr(en, "tzinfo", None) else en.replace(tzinfo=now.tzinfo)
            m = TC_URL_RE.search(" ".join(str(ev.get(k, "")) for k in ("LOCATION", "DESCRIPTION", "URL", "X-ALT-DESC")))
            if m and en > now:
                out.append({"uid": str(ev.get("UID")), "title": str(ev.get("SUMMARY", "ВКС")), "start": st, "end": en, "url": m.group(1)})
    return sorted(out, key=lambda e: e["start"])


def spawn_command(*args):
    frozen = getattr(sys, "frozen", False)
    entry = "windows_app.py" if WIN else "meetrec.py"
    command = [sys.executable] if frozen else [sys.executable, str(HERE / entry)]
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"} if frozen else None
    with LOG.open("a", encoding="utf-8") as stderr:
        subprocess.Popen([*command, *args], stdout=subprocess.DEVNULL, stderr=stderr,
                         start_new_session=True, env=env)


def cmd_schedule(_a):
    st = json.loads(SCHED_STATE.read_text(encoding="utf-8")) if SCHED_STATE.exists() else {"launched": {}}
    # повтор неудачных загрузок раз в 10 минут
    if time.time() - st.get("retry_at", 0) > 600 and not LOCK.exists():
        st["retry_at"] = time.time()
        if any(r.get("Статус", "").startswith("ошибка") for r in reg_load()):
            spawn_command("retry")
    if vault(CFG["ics_urls_key"]):
        _calendars()
        now = dt.datetime.now().astimezone()
        for ev in upcoming_events(hours=1, back_minutes=20):
            key = f"{ev['uid']}|{ev['start'].isoformat()}"
            if key in st["launched"] or st.get("skip", {}).get(key):
                continue
            if ev["start"] - dt.timedelta(minutes=CFG["join_before_minutes"]) <= now <= ev["start"] + dt.timedelta(minutes=15):
                st["launched"][key] = now.isoformat()
                if LOCK.exists():
                    log(f"пропуск «{ev['title']}»: уже идёт другая запись")
                    continue
                log(f"Планировщик: «{ev['title']}» {ev['start']:%H:%M}")
                spawn_command("join", ev["url"], "--title", ev["title"])
    st["launched"] = dict(list(st["launched"].items())[-300:])
    SCHED_STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


# ───────────────────────── CLI ─────────────────────────
def main():
    p = argparse.ArgumentParser(prog="meet", description="Автозапись встреч TrueConf и Телемост → Nextcloud → реестр")
    sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("setup").set_defaults(f=cmd_setup)
    j = sp.add_parser("join"); j.add_argument("url"); j.add_argument("--title"); j.add_argument("--until")
    j.add_argument("--planned-end"); j.set_defaults(f=cmd_join)
    r = sp.add_parser("record"); r.add_argument("--title"); r.add_argument("--until")
    r.add_argument("--platform", choices=["auto", "trueconf", "telemost"], default="auto"); r.set_defaults(f=cmd_record)
    sp.add_parser("stop").set_defaults(f=cmd_stop)
    u = sp.add_parser("upload"); u.add_argument("file"); u.add_argument("--title"); u.add_argument("--start")
    u.set_defaults(f=cmd_upload)
    sp.add_parser("retry").set_defaults(f=cmd_retry)
    sp.add_parser("rebuild-registry").set_defaults(f=cmd_rebuild_registry)
    sp.add_parser("schedule").set_defaults(f=cmd_schedule)
    sp.add_parser("status").set_defaults(f=cmd_status)
    sp.add_parser("test-nextcloud").set_defaults(f=cmd_test_nextcloud)
    a = p.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: STOP_FLAG.write_text("sigterm"))
    a.f(a)


if __name__ == "__main__":
    main()
