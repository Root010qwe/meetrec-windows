#!/usr/bin/env python3
"""Meetrec — приложение в menu bar для meetrec. Только интерфейс: всю работу делает meetrec.py в фоне."""
import csv, datetime as dt, json, os, plistlib, re, subprocess, sys, time
from pathlib import Path

from Foundation import NSBundle
_info = NSBundle.mainBundle().infoDictionary()
_info["LSUIElement"] = "1"  # без иконки в Dock
import rumps

HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(HERE))
import meetrec as M  # noqa: E402

FROZEN = getattr(sys, "frozen", False)
PY = sys.executable
SCRIPT = str(HERE / "meetrec.py")
SETTINGS = M.STATE_DIR / "settings.json"
SCHED_PLIST = Path.home() / "Library/LaunchAgents/org.meetrec.schedule.plist"
UID = os.getuid()

IDLE, REC, BUSY = "◉ Meetrec", "🔴", "⏳"


def cli_cmd(*args):
    return [PY, *args] if FROZEN else [PY, SCRIPT, *args]


def cli_env():
    return {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"} if FROZEN else None


def save_macos_settings(data):
    cur = {}
    if SETTINGS.exists():
        try:
            cur = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            cur = {}
    cur.update(data)
    if "local_dir" in cur and cur["local_dir"]:
        cur["registry_local"] = str(Path(os.path.expanduser(cur["local_dir"])) / "реестр.csv")
    tmp = SETTINGS.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS)
    M.CFG.update(cur)


def run_bg(*args):
    """Запустить meetrec в фоне, независимо от приложения (запись не прервётся при выходе из меню)."""
    subprocess.Popen(cli_cmd(*args), stdout=subprocess.DEVNULL, stderr=open(M.LOG, "a"),
                     start_new_session=True, cwd=str(Path.home()), env=cli_env())


def clipboard():
    try:
        return subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=2).stdout.strip()
    except Exception:
        return ""


def sched_enabled():
    r = subprocess.run(["launchctl", "print", f"gui/{UID}/org.meetrec.schedule"], capture_output=True)
    return r.returncode == 0


def fmt_dur(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def reset_sub(item):
    if getattr(item, "_menu", None) is not None:
        item.clear()


def read_current():
    if not M.CURRENT.exists() or not M.LOCK.exists():
        return None
    try:
        d = json.loads(M.CURRENT.read_text())
        os.kill(int(d.get("pid", 0)), 0)
        return d
    except Exception:
        return None


def last_registry(n=8):
    p = Path(os.path.expanduser(M.CFG["registry_local"]))
    if not p.exists():
        return []
    return M.reg_load()[:n]  # реестр отсортирован: новые сверху


class App(rumps.App):
    def __init__(self):
        super().__init__("Meetrec", title=IDLE, quit_button=None)
        self.status = rumps.MenuItem("Ожидание")
        self.rec_now = rumps.MenuItem("⏺ Записать текущую встречу (TrueConf / Телемост)…", callback=self.on_record)
        self.join = rumps.MenuItem("🔗 Зайти по ссылке и записать…", callback=self.on_join)
        self.stop = rumps.MenuItem("⏹ Остановить запись", callback=self.on_stop)
        self.upcoming = rumps.MenuItem("📅 Ближайшие ВКС")
        self.auto = rumps.MenuItem("Автозапись по календарю", callback=self.on_toggle_auto)
        self.recent = rumps.MenuItem("🗂 Последние записи")
        self.last_link = rumps.MenuItem("📋 Скопировать последнюю ссылку", callback=self.on_copy_last)
        self.menu = [
            self.status, None,
            self.rec_now, self.join, self.stop, None,
            self.upcoming, self.auto, None,
            self.recent, self.last_link,
            rumps.MenuItem("⬆️ Загрузить файл вручную…", callback=self.on_upload),
            rumps.MenuItem("🔁 Повторить неудачные загрузки", callback=lambda _: run_bg("retry")),
            rumps.MenuItem("📄 Открыть реестр", callback=self.on_open_registry),
            rumps.MenuItem("☁️ Папка записей в Nextcloud", callback=self.on_open_nc),
            rumps.MenuItem("📁 Локальная папка записей", callback=lambda _: subprocess.run(["open", os.path.expanduser(M.CFG["local_dir"])])),
            rumps.MenuItem("⚙️ Выбрать папку для сохранения видео…", callback=self.on_choose_folder),
            None,
            rumps.MenuItem("Лог", callback=lambda _: subprocess.run(["open", "-a", "Console", str(M.LOG)])),
            rumps.MenuItem("Проверить Nextcloud", callback=self.on_test_nc),
            rumps.MenuItem("Перенастроить OBS", callback=lambda _: run_bg("setup")),
            None,
            rumps.MenuItem("Выйти из меню", callback=lambda _: rumps.quit_application()),
        ]
        os.makedirs(os.path.expanduser(M.CFG["local_dir"]), exist_ok=True)
        self._slow_tick = 0
        self.states = M.platform_states()  # TrueConf и Телемост
        self._warned = {"mic": False, "cam": False}
        self.refresh_slow()
        self.timer = rumps.Timer(self.tick, 1)
        self.timer.start()

    # ── состояние ──
    def tick(self, _):
        cur = read_current()
        if cur and cur.get("phase") == "recording":
            el = (dt.datetime.now() - dt.datetime.fromisoformat(cur["start"])).total_seconds()
            self.title = f"{REC} {fmt_dur(el)}"
            self.status.title = f"Идёт запись: {cur.get('title', '')}"[:70]
        elif cur and cur.get("phase") == "joining":
            self.title = f"{BUSY} вход"
            self.status.title = f"Захожу в ВКС: {cur.get('title', '')}"[:70]
        elif cur and cur.get("phase") == "uploading":
            self.title = f"{BUSY} ↑"
            self.status.title = f"Загружаю в Nextcloud: {cur.get('title', '')}"[:70]
        else:
            self.title = IDLE
            self.status.title = "Ожидание — запись не идёт"
        # TrueConf: не включён ли мой микрофон или камера
        if self._slow_tick % 3 == 0:  # логи встреч читаем раз в 3 с
            for st in self.states.values():
                st.update()
        live = [st for st in self.states.values() if st.in_conf]
        t = live[0] if live else next(iter(self.states.values()))
        warn = ""
        if t.in_conf and t.mic_on:
            warn += "🎙"
        if t.in_conf and t.cam_on:
            warn += "📷"
        for k, on, text in (("mic", t.in_conf and t.mic_on, "МИКРОФОН ВО ВСТРЕЧЕ ВКЛЮЧЁН — тебя слышат"),
                            ("cam", t.in_conf and t.cam_on, "КАМЕРА ВО ВСТРЕЧЕ ВКЛЮЧЕНА — тебя видят")):
            if on and not self._warned[k]:
                M.notify(text, sound="Sosumi")
            self._warned[k] = on
        if warn:
            self.title = f"{warn}❗ {self.title}"
            self.status.title = ("🎙 Микрофон ВКЛ  " if t.mic_on else "") + ("📷 Камера ВКЛ  " if t.cam_on else "") + "· " + self.status.title
        if cur and cur.get("phase") == "uploading" and cur.get("progress") is not None:
            self.title = f"{BUSY} ↑{cur['progress']}%"
        busy = cur is not None
        self.rec_now.set_callback(None if busy else self.on_record)
        self.join.set_callback(None if busy else self.on_join)
        self.stop.set_callback(self.on_stop if busy and cur.get("phase") in ("recording", "joining") else None)
        self._slow_tick += 1
        if self._slow_tick >= 30:
            self._slow_tick = 0
            self.refresh_slow()

    def refresh_slow(self):
        self.auto.state = 1 if sched_enabled() else 0
        # ближайшие ВКС
        reset_sub(self.upcoming)
        try:
            evs = M.upcoming_events(36)
        except Exception:
            evs = []
        if not list(M.STATE_DIR.glob("cal*.ics")):
            self.upcoming.add(rumps.MenuItem("Календарь не подключён (vault set meetrec/ics-urls)"))
        elif not evs:
            self.upcoming.add(rumps.MenuItem("Нет ВКС в ближайшие 36 ч"))
        for e in evs[:10]:
            label = f"{e['start']:%d.%m %H:%M}–{e['end']:%H:%M}  {e['title']}"[:80]
            self.upcoming.add(rumps.MenuItem(label, callback=lambda _, e=e: self.join_event(e)))
        # последние записи
        reset_sub(self.recent)
        rows = last_registry()
        if not rows:
            self.recent.add(rumps.MenuItem("Пока пусто"))
        for r in rows:
            ok = r.get("Статус") == "загружено"
            icon = "✅" if ok else ("📁" if r.get("Статус") == "архив" else "⚠️")
            label = f"{icon} {r.get('Дата', '')} {r.get('Начало', '')}  {r.get('Тема', '') or '—'}"[:80]
            link = r.get("Публичная ссылка", "")
            self.recent.add(rumps.MenuItem(label, callback=(lambda _, l=link: subprocess.run(["open", l])) if link else None))

    # ── действия ──
    def join_event(self, e):
        if read_current():
            rumps.alert("Уже идёт запись", "Сначала остановите текущую.")
            return
        run_bg("join", e["url"], "--title", e["title"])
        M.notify("Захожу в ВКС" + ": " + e["title"])

    def on_record(self, _):
        w = rumps.Window("Запишу встречу TrueConf или Телемоста, в которой ты сидишь (или в которую зайдёшь в ближайшие 15 мин).\nТема встречи (пусто = название из приложения):", "Записать текущую ВКС",
                         default_text="", ok="Записать", cancel="Отмена", dimensions=(320, 24))
        r = w.run()
        if r.clicked:
            run_bg("record", *(["--title", r.text.strip()] if r.text.strip() else []))

    def on_join(self, _):
        clip = clipboard()
        default = clip if re.match(r"https?://\S+/(c|j)/\S+$|trueconf:", clip) else ""
        w = rumps.Window("Ссылка на встречу: TrueConf (https://…/c/…) или Телемост (https://telemost.yandex.ru/j/…).\nМожно добавить тему через « | »:  ссылка | Тема",
                         "Зайти и записать", default_text=default, ok="Зайти", cancel="Отмена", dimensions=(420, 24))
        r = w.run()
        if not r.clicked or not r.text.strip():
            return
        url, _, title = (p.strip() for p in r.text.partition("|"))
        args = ["join", url] + (["--title", title] if title else [])
        run_bg(*args)

    def on_stop(self, _):
        M.STOP_FLAG.write_text(dt.datetime.now().isoformat())
        self.status.title = "Останавливаю…"

    def on_toggle_auto(self, item):
        if sched_enabled():
            subprocess.run(["launchctl", "bootout", f"gui/{UID}", str(SCHED_PLIST)], capture_output=True)
        else:
            SCHED_PLIST.parent.mkdir(parents=True, exist_ok=True)
            with SCHED_PLIST.open("wb") as file:
                plistlib.dump({
                    "Label": "org.meetrec.schedule",
                    "ProgramArguments": cli_cmd("schedule"),
                    "StartInterval": 60,
                    "StandardOutPath": str(M.LOG),
                    "StandardErrorPath": str(M.LOG),
                }, file)
            result = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{UID}", str(SCHED_PLIST)],
                capture_output=True, text=True,
            )
            if result.returncode:
                rumps.alert("Планировщик Meetrec", result.stderr.strip())
        time.sleep(0.5)
        item.state = 1 if sched_enabled() else 0

    def on_copy_last(self, _):
        if M.LAST.exists():
            d = json.loads(M.LAST.read_text())
            if d.get("link"):
                subprocess.run(["pbcopy"], input=d["link"].encode())
                M.notify("Ссылка скопирована" + ": " + d.get("title", ""))
                return
        rumps.alert("Нет загруженных записей")

    def on_upload(self, _):
        r = subprocess.run(["osascript", "-e", 'POSIX path of (choose file with prompt "Выберите запись для загрузки" '
                            f'default location (POSIX file "{os.path.expanduser(M.CFG["local_dir"])}"))'],
                           capture_output=True, text=True)
        f = r.stdout.strip()
        if not f:
            return
        w = rumps.Window("Тема встречи:", "Загрузить в Nextcloud", default_text=Path(f).stem,
                         ok="Загрузить", cancel="Отмена", dimensions=(320, 24)).run()
        if w.clicked:
            run_bg("upload", f, "--title", w.text.strip() or Path(f).stem)

    def on_open_registry(self, _):
        if M.CFG["nextcloud_url"] and M.CFG["nextcloud_root"]:
            import urllib.parse
            root = M.CFG["nextcloud_root"].strip("/")
            subprocess.run(["open", f"{M.CFG['nextcloud_url']}/apps/files/?dir=/{urllib.parse.quote(root)}&openfile=true&scrollto={urllib.parse.quote(M.CFG['registry_remote_name'])}"])
            return
        p = os.path.expanduser(M.CFG["registry_local"])
        if os.path.exists(p):
            subprocess.run(["open", p])
        else:
            rumps.alert("Реестр ещё пуст", "Он появится после первой записи.")

    def on_open_nc(self, _):
        root = M.CFG["nextcloud_root"].strip("/")
        import urllib.parse
        subprocess.run(["open", f"{M.CFG['nextcloud_url']}/apps/files/?dir=/{urllib.parse.quote(root)}"])

    def on_choose_folder(self, _):
        cur_dir = Path(os.path.expanduser(M.CFG["local_dir"]))
        cur_dir.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            ["osascript", "-e", f'POSIX path of (choose folder with prompt "Выберите папку для сохранения видео" default location (POSIX file "{cur_dir}"))'],
            capture_output=True, text=True,
        )
        chosen = r.stdout.strip()
        if not chosen:
            return
        folder = Path(chosen)
        folder.mkdir(parents=True, exist_ok=True)
        save_macos_settings({"local_dir": str(folder)})
        M.notify(f"Папка для видео: {folder}")

    def on_test_nc(self, _):
        r = subprocess.run(cli_cmd("test-nextcloud"), capture_output=True, text=True, timeout=120, env=cli_env())
        rumps.alert("Nextcloud", (r.stdout or r.stderr).strip()[-400:])


CLI_COMMANDS = {"setup", "join", "record", "stop", "upload", "retry", "rebuild-registry", "schedule", "status", "test-nextcloud", "-h", "--help"}


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in CLI_COMMANDS:
        M.main()
    else:
        for helper in (
            Path(sys.executable).resolve().parent.parent / "Resources/TrueConfLogMirror.app",
            HERE / "dist/TrueConfLogMirror.app",
        ):
            if helper.is_dir():
                subprocess.run(["open", "-g", str(helper)], capture_output=True)
                break
        App().run()
