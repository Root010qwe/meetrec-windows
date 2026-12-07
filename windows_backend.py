"""Windows platform integration for the meeting recorder."""
import base64
import contextlib
import ctypes
from ctypes import wintypes
import datetime as dt
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

import obsws_python as obs
from obsws_python.error import OBSSDKRequestError
import pywintypes
import win32api
import win32cred
import win32event
import win32gui
import win32process

import meetrec as M

OBS_ROOT = Path(os.environ["APPDATA"]) / "obs-studio"
MUTEX = "Local\\Meetrec.Windows.Operation"
CREDENTIAL_PREFIX = "Meetrec/"
EXES = {
    "trueconf": {"trueconf.exe", "trueconf client.exe"},
    "telemost": {"telemost.exe", "yandex.telemost.exe", "yandextelemost.exe", "yandex telemost.exe"},
}
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
]
_operation = None


def credential(key):
    if not key:
        return None
    try:
        value = win32cred.CredRead(CREDENTIAL_PREFIX + key, win32cred.CRED_TYPE_GENERIC)
    except pywintypes.error as exc:
        if exc.winerror == 1168:
            return None
        raise
    blob = value["CredentialBlob"]
    return blob.decode("utf-16-le") if isinstance(blob, bytes) else blob


def save_credential(key, value):
    target = CREDENTIAL_PREFIX + key
    if value:
        win32cred.CredWrite(dict(Type=win32cred.CRED_TYPE_GENERIC, TargetName=target,
                                 CredentialBlob=value,
                                 Persist=win32cred.CRED_PERSIST_LOCAL_MACHINE), 0)
    else:
        with contextlib.suppress(pywintypes.error):
            win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)


def process_exe(pid):
    try:
        process = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    except pywintypes.error:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        if kernel.QueryFullProcessImageNameW(int(process), 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
    finally:
        process.Close()
    return ""


def app_running(bundle):
    pk = "trueconf" if bundle == M.CFG["trueconf_bundle"] else "telemost"
    return any(process_exe(pid).lower() in EXES[pk] for pid in win32process.EnumProcesses())


def windows(pk):
    matches = []

    def collect(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd)
        if not title:
            return True
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right - left < 200 or bottom - top < 150:
            return True
        exe = process_exe(win32process.GetWindowThreadProcessId(hwnd)[1])
        if exe.lower() in EXES[pk]:
            cls = win32gui.GetClassName(hwnd)
            priority = any(hint.casefold() in title.casefold() for hint in M.PLATFORMS[pk]["win_hint"])
            matches.append((priority, (right - left) * (bottom - top), hwnd, title, cls, exe))
        return True

    win32gui.EnumWindows(collect, None)
    return sorted(matches, reverse=True)


def obs_window(window):
    return ":".join(part.replace("#", "#22").replace(":", "#3A") for part in window[3:])


class TelemostState(M.TMState):
    def log_path(self):
        if M.CFG["telemost_log"]:
            return Path(os.path.expandvars(M.CFG["telemost_log"]))
        return _find_telemost_log()


def _find_telemost_log():
    directories = [Path(os.environ[key]) for key in ("LOCALAPPDATA", "APPDATA")]
    for directory in directories:
        for folder in ("Yandex/Telemost", "Yandex.Telemost", "Yandex/Yandex.Telemost", "Yandex/YandexTelemost", "Telemost"):
            for log_dir in ("log", "logs"):
                path = directory / folder / log_dir / "bridge.log"
                if path.is_file():
                    return path
    return directories[0] / "Yandex/Telemost/log/bridge.log"


def notify(message, title="Запись Meetrec", sound=None):
    M.log(message)


def valid_url(url):
    url = url.strip()
    if any(char.isspace() or ord(char) < 32 for char in url):
        raise ValueError("Вставьте одну ссылку на встречу")
    if re.fullmatch(r"trueconf:[/\\]+c[/\\]+[0-9A-Za-z]+[^<>]*", url, re.IGNORECASE):
        return url
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or not parsed.hostname:
        raise ValueError("Вставьте HTTPS-ссылку на встречу")
    if parsed.hostname in {"telemost.yandex.ru", "telemost.360.yandex.ru"}:
        if re.fullmatch(r"/j/\d+/?", parsed.path):
            return url
    elif re.fullmatch(r"/c/[0-9A-Za-z]+/?", parsed.path):
        return url
    raise ValueError("Поддерживаются ссылки на встречи TrueConf и Телемоста")


def clipboard_url(text):
    for match in re.finditer(r"""(?:https://|trueconf:)[^\s<>"']+""", text, re.IGNORECASE):
        try:
            return valid_url(match.group().rstrip(".,;)]»"))
        except ValueError:
            continue
    return ""


def platform_of(url):
    return "telemost" if urlsplit(url).hostname in {"telemost.yandex.ru", "telemost.360.yandex.ru"} else "trueconf"


def open_meeting(url, pk="trueconf"):
    url = valid_url(url)
    if pk == "trueconf" and url.lower().startswith("trueconf:") and M.CFG["trueconf_exe"]:
        exe = validate_client_exe(M.CFG["trueconf_exe"], "trueconf")
        subprocess.Popen([str(exe), "trueconf", url], cwd=exe.parent)
    else:
        if pk == "telemost" and M.CFG["telemost_exe"] and not app_running(M.PLATFORMS[pk]["bundle"]):
            open_telemost()
        os.startfile(url)


def validate_client_exe(value, pk):
    exe = Path(value)
    if not exe.is_absolute() or exe.name.lower() not in EXES[pk] or not exe.is_file():
        raise ValueError(f"Выберите исполняемый файл {M.PLATFORMS[pk]['name']}.")
    return exe


def open_trueconf(path=None):
    path = M.CFG["trueconf_exe"] if path is None else path
    if path:
        os.startfile(validate_client_exe(path, "trueconf"))
        return
    for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if root := os.environ.get(key):
            exe = Path(root) / "TrueConf/Client/TrueConf.exe"
            if exe.is_file():
                os.startfile(exe)
                return
    raise RuntimeError("Установите настольный клиент TrueConf с рабочей гостевой страницы или сайта TrueConf")


def open_telemost(path=None):
    path = M.CFG["telemost_exe"] if path is None else path
    if path:
        os.startfile(validate_client_exe(path, "telemost"))
        return
    for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if root := os.environ.get(key):
            exe = Path(root) / "Yandex/YandexTelemost/YandexTelemost.exe"
            if exe.is_file():
                os.startfile(exe)
                return
    raise RuntimeError("Установите Яндекс Телемост или укажите путь к YandexTelemost.exe.")


def acquire_lock():
    global _operation
    handle = win32event.CreateMutex(None, False, MUTEX)
    if win32event.WaitForSingleObject(handle, 0) not in (0, 0x80):
        handle.Close()
        raise RuntimeError("Дождитесь окончания записи или загрузки")
    _operation = handle
    try:
        M.STOP_FLAG.unlink(missing_ok=True)
        M.LOCK.write_text(str(os.getpid()), encoding="utf-8")
        kernel.SetThreadExecutionState(0x80000001)
    except Exception:
        release_lock()
        raise


def release_lock():
    global _operation
    try:
        for path in (M.LOCK, M.STOP_FLAG, M.CURRENT):
            path.unlink(missing_ok=True)
    finally:
        kernel.SetThreadExecutionState(0x80000000)
        if _operation is not None:
            win32event.ReleaseMutex(_operation)
            _operation.Close()
            _operation = None


def busy():
    handle = win32event.CreateMutex(None, False, MUTEX)
    try:
        status = win32event.WaitForSingleObject(handle, 0)
        if status in (0, 0x80):
            win32event.ReleaseMutex(handle)
            return False
        return True
    finally:
        handle.Close()


def obs_config_path():
    root = Path(M.CFG.get("obs_config_dir") or OBS_ROOT)
    return root / "plugin_config/obs-websocket/config.json"


def obs_settings():
    path = obs_config_path()
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise RuntimeError("В OBS включите «Инструменты → Настройки сервера WebSocket»") from None
    if not cfg.get("server_enabled") or not cfg.get("auth_required") or not cfg.get("server_password"):
        raise RuntimeError("Включите сервер WebSocket OBS и аутентификацию паролем")
    return cfg


def obs_exe():
    if M.CFG["obs_exe"]:
        return Path(M.CFG["obs_exe"])
    for root in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if root:
            path = Path(root) / "obs-studio/bin/64bit/obs64.exe"
            if path.is_file():
                return path
    return None


def obs_running():
    return any(process_exe(pid).lower() == "obs64.exe" for pid in win32process.EnumProcesses())


def prepare_obs():
    path = obs_config_path()
    cfg = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    if not cfg.get("server_enabled"):
        if obs_running():
            raise RuntimeError("В открытом OBS включите сервер и пароль: Инструменты → Настройки сервера WebSocket.")
        if not obs_exe() or not obs_exe().is_file():
            raise RuntimeError("Установите OBS Studio. Для переносной копии укажите путь к obs64.exe.")
        cfg.update(server_enabled=True, auth_required=True, first_load=False)
        if not cfg.get("server_password"):
            cfg["server_password"] = secrets.token_urlsafe(24)
        cfg.setdefault("server_port", 4455)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        temp.replace(path)
    client = obs_client()
    try:
        version = client.get_version().obs_version
        kinds = client.get_input_kind_list(True).input_kinds
        if not {"window_capture", "wasapi_process_output_capture", "wasapi_input_capture"} <= set(kinds):
            raise RuntimeError("В этой установке OBS нет нужных источников захвата")
        return f"OBS {version} готов к записи."
    finally:
        client.disconnect()


def obs_client():
    cfg = obs_settings()

    def connect():
        return obs.ReqClient(host="127.0.0.1", port=cfg["server_port"], password=cfg["server_password"], timeout=3)

    try:
        return connect()
    except Exception:
        exe = obs_exe()
        if exe and exe.is_file() and not obs_running():
            dll_dir = ctypes.create_unicode_buffer(32768)
            kernel.GetDllDirectoryW(len(dll_dir), dll_dir)
            kernel.SetDllDirectoryW(None)
            try:
                subprocess.Popen([str(exe), "--minimize-to-tray"], cwd=exe.parent)
            finally:
                kernel.SetDllDirectoryW(dll_dir.value or None)
            for _ in range(30):
                if M.STOP_FLAG.exists() and M.LOCK.exists():
                    raise RuntimeError("Подключение отменено")
                time.sleep(1)
                try:
                    return connect()
                except Exception:
                    continue
        raise RuntimeError("OBS недоступен. Запустите OBS и проверьте настройки WebSocket") from None


def obs_when_ready(request):
    for _ in range(24):
        try:
            return request()
        except OBSSDKRequestError as exc:
            if exc.code != 207:
                raise
            if M.STOP_FLAG.exists() and M.LOCK.exists():
                raise RuntimeError("Подключение отменено") from None
            time.sleep(0.25)
    raise RuntimeError("OBS не готов. Дождитесь окончания переключения сцен и повторите запись.")


def configure_obs_group(get_state, names, current, create, select, name):
    state = obs_when_ready(get_state)
    if name not in getattr(state, names):
        obs_when_ready(lambda: create(name))
        for _ in range(25):
            time.sleep(0.2)
            state = obs_when_ready(get_state)
            if name in getattr(state, names):
                break
    if name != getattr(state, current):
        obs_when_ready(lambda: select(name))
        for _ in range(25):
            time.sleep(0.2)
            if name == getattr(obs_when_ready(get_state), current):
                return
        raise RuntimeError(f"OBS не переключился на «{name}»")


def ensure_obs_scene(client, base):
    def scenes():
        return {item["sceneName"] for item in obs_when_ready(client.get_scene_list).scenes}

    available = scenes()
    sources = {item["inputName"] for item in obs_when_ready(client.get_input_list).inputs}
    # OBS versions may reject a scene if an input already uses its name.
    for index in range(12):
        name = base if index == 0 else f"Meetrec · {base}" + (f" ({index})" if index > 1 else "")
        if name in sources:
            continue
        if name in available:
            return name
        try:
            obs_when_ready(lambda: client.create_scene(name))
            return name
        except OBSSDKRequestError as exc:
            if exc.code != 601:
                raise
            available = scenes()
            if name in available:
                return name
    raise RuntimeError(f"OBS не смог подготовить сцену для «{base}».")


def select_obs_profile(client, pk):
    if obs_when_ready(client.get_record_status).output_active or obs_when_ready(client.get_stream_status).output_active:
        raise RuntimeError("OBS уже записывает или ведёт трансляцию")
    cfg = M.CFG
    col, profile = cfg["obs_collection"], cfg["obs_profile"]
    configure_obs_group(client.get_scene_collection_list, "scene_collections", "current_scene_collection_name",
                        client.create_scene_collection, client.set_current_scene_collection, col)
    configure_obs_group(client.get_profile_list, "profiles", "current_profile_name",
                        client.create_profile, client.set_current_profile, profile)
    scene = ensure_obs_scene(client, M.PLATFORMS[pk]["scene"])
    obs_when_ready(lambda: client.set_current_program_scene(scene))
    local_dir = M.X(cfg["local_dir"])
    local_dir.mkdir(parents=True, exist_ok=True)
    output_changed = False
    for category, key, value in (
        ("Output", "Mode", "Simple"),
        ("SimpleOutput", "RecQuality", "Stream"),
        ("SimpleOutput", "StreamEncoder", "x264"),
        ("SimpleOutput", "RecEncoder", "x264"),
        ("SimpleOutput", "RecFormat2", "hybrid_mp4"),
        ("Output", "FilenameFormatting", "%CCYY-%MM-%DD %hh-%mm-%ss"),
    ):
        old_value = client.get_profile_parameter(category, key).parameter_value
        if old_value != value:
            client.set_profile_parameter(category, key, value)
            output_changed = True
    if output_changed:
        # OBS creates muxers and encoders when it loads a profile.
        other = next((name for name in client.get_profile_list().profiles if name != profile), None)
        if other:
            for name in (other, profile):
                configure_obs_group(client.get_profile_list, "profiles", "current_profile_name",
                                    client.create_profile, client.set_current_profile, name)
    client.send("SetRecordDirectory", {"recordDirectory": str(local_dir)})
    client.send("SetVideoSettings", {"fpsNumerator": cfg["obs_fps"], "fpsDenominator": 1,
                                    "baseWidth": 1920, "baseHeight": 1080,
                                    "outputWidth": 1280, "outputHeight": 720})
    special = client.get_special_inputs()
    for channel in ("desktop1", "desktop2", "mic1", "mic2", "mic3", "mic4"):
        name = getattr(special, channel, None)
        if isinstance(name, str) and name:
            client.set_input_mute(name, True)
    return scene


def configure_sources(client, pk, scene, window, mic_active):
    pf = M.PLATFORMS[pk]
    items = client.get_scene_item_list(scene).scene_items
    names = {item["inputName"] for item in client.get_input_list().inputs}
    window_name = pf["win_src"]
    audio_name = f"{pf['name']} — звук Windows"
    mic_name = "Микрофон Meetrec Windows"
    allowed_sources = {window_name, audio_name, mic_name}
    for item in items:
        if item["sourceName"] not in allowed_sources:
            client.set_scene_item_enabled(scene, item["sceneItemId"], False)
    value = obs_window(window)
    configured = [
        (window_name, "window_capture", {"window": value, "method": 2, "priority": 2,
                                          "cursor": False, "capture_audio": False}),
        (audio_name, "wasapi_process_output_capture", {"window": value, "priority": 2}),
        (mic_name, "wasapi_input_capture", {"device_id": "default"}),
    ]
    for name, kind, settings in configured:
        if name in names:
            client.set_input_settings(name, settings, True)
        else:
            client.create_input(scene, name, kind, settings, name != mic_name)
        item_id = next((item["sceneItemId"] for item in items if item["sourceName"] == name), None)
        if item_id is None:
            if name in names:
                item_id = client.create_scene_item(scene, name, name != mic_name).scene_item_id
            else:
                item_id = client.get_scene_item_id(scene, name).scene_item_id
        client.set_scene_item_enabled(scene, item_id, name != mic_name or mic_active)
        if name != window_name:
            client.set_input_mute(name, name == mic_name and not mic_active)
            client.set_input_audio_monitor_type(name, "OBS_MONITORING_TYPE_NONE")
        if name == window_name:
            client.set_scene_item_transform(scene, item_id, {
                "boundsType": "OBS_BOUNDS_SCALE_INNER", "boundsWidth": 1920,
                "boundsHeight": 1080, "boundsAlignment": 0, "alignment": 5,
                "positionX": 0, "positionY": 0,
            })
            window_item = item_id
    return window_item, mic_name, audio_name


class PrivateNextcloud(M.NC):
    def __init__(self, base=None, user=None, password=None):
        self.request_timeout = 90 if base is None else 10
        self.request_attempts = 2 if base is None else 1
        if base is None:
            base = M.CFG["nextcloud_url"]
            user = credential(M.CFG["nextcloud_user_key"])
            password = credential(M.CFG["nextcloud_pass_key"])
        self.base = nextcloud_url(base)
        if not user or not password:
            raise RuntimeError("Укажите логин и пароль приложения Nextcloud")
        self.user = user
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.dav = f"{self.base}/remote.php/dav/files/{quote(user, safe='')}"
        if "@" in user:
            with contextlib.suppress(Exception):
                _, raw = self.req("GET", f"{self.base}/ocs/v1.php/cloud/user?format=json")
                uid = (json.loads(raw).get("ocs", {}).get("data") or {}).get("id")
                if uid:
                    self.user = uid
                    self.dav = f"{self.base}/remote.php/dav/files/{quote(uid, safe='')}"

    def public_link(self, path):
        query = b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><oc:fileid/></d:prop></d:propfind>'
        _, response = self.req("PROPFIND", self.path_url(path), data=query, headers={"Depth": "0"})
        file_id = ElementTree.fromstring(response).findtext(".//{http://owncloud.org/ns}fileid")
        if not file_id or not file_id.isdigit():
            raise RuntimeError("Nextcloud не вернул идентификатор записи")
        return f"{self.base}/f/{file_id}"


def nextcloud_url(value):
    parsed = urlsplit(value.strip())
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or any(char.isspace() for char in value.strip())):
        raise ValueError("Введите адрес Nextcloud, начиная с https://")
    return value.strip().rstrip("/")


def cloud_configured():
    return M.CFG["nextcloud_url"].startswith("https://") and bool(M.CFG["nextcloud_root"].strip("/"))


def join_record(url):
    url = valid_url(url)
    pk = platform_of(url)
    acquire_lock()
    try:
        state = M.PLATFORMS[pk]["state"]()
        if state.update().in_conf:
            raise RuntimeError("В клиенте уже идёт встреча. Выйдите из неё или выберите «Записать открытую встречу».")
        title = None
        M.set_phase("joining", title=M.PLATFORMS[pk]["name"])
        if pk == "trueconf" and url.startswith("https://"):
            try:
                link, title = M.resolve_deeplink(url)
            except RuntimeError:
                link = url
        else:
            link = url
        if M.STOP_FLAG.exists():
            return "Подключение отменено"
        try:
            open_meeting(link, pk)
        except OSError as exc:
            if pk != "trueconf" or getattr(exc, "winerror", None) not in {2, 1155}:
                raise
            if url.startswith("https://") and link != url:
                open_meeting(url, pk)
            else:
                raise RuntimeError("Windows не открывает ссылки TrueConf. Установите и один раз запустите настольный клиент.") from None
        client = obs_client()
        try:
            scene = select_obs_profile(client, pk)
            if M.wait_for_conf({pk: state}, M.CFG["wait_join_minutes"]) != pk:
                if M.STOP_FLAG.exists():
                    return "Подключение отменено"
                raise RuntimeError("Вход не обнаружен. Подключитесь в настольном клиенте и запишите открытую встречу.")
            conf_id = M.conf_id_from(url) if pk == "trueconf" else urlsplit(url).path.strip("/").split("/")[-1]
            return _record(client, scene, state, title, conf_id, None, pk)
        finally:
            client.disconnect()
    finally:
        release_lock()


def record_open():
    acquire_lock()
    try:
        states = M.platform_states()
        active = [(pk, state) for pk, state in states.items() if state.update().in_conf]
        if len(active) != 1:
            raise RuntimeError("Откройте одну встречу в TrueConf или Телемосте и убедитесь, что вы вошли.")
        pk, state = active[0]
        M.set_phase("preparing", title=M.PLATFORMS[pk]["name"])
        return record_session(state, "", getattr(state, "meeting_id", ""), pk=pk)
    finally:
        release_lock()


def record_session(state, title, conf_id, until=None, pk="trueconf"):
    client = obs_client()
    try:
        scene = select_obs_profile(client, pk)
        return _record(client, scene, state, title, conf_id, until, pk)
    finally:
        client.disconnect()


def _record(client, scene, state, title, conf_id, until, pk):
    for _ in range(30):
        if M.STOP_FLAG.exists():
            return "Подключение отменено"
        choices = windows(pk)
        if choices:
            break
        time.sleep(0.3)
    else:
        raise RuntimeError("Откройте видимое окно встречи и повторите запись")
    window = choices[0]
    state and state.update()
    if M.STOP_FLAG.exists() or (state and not state.in_conf):
        return
    window_item, mic, audio = configure_sources(client, pk, scene, window, bool(state and state.mic_on))
    for _ in range(30):
        if M.STOP_FLAG.exists():
            return
        transform = client.get_scene_item_transform(scene, window_item).scene_item_transform
        if transform["sourceWidth"] > 0 and transform["sourceHeight"] > 0:
            break
        time.sleep(0.3)
    else:
        raise RuntimeError("OBS не получил изображение из окна встречи")
    cfg = obs_settings()
    try:
        watch = obs.EventClient(host="127.0.0.1", port=cfg["server_port"],
                                password=cfg["server_password"], subs=obs.Subs.INPUTVOLUMEMETERS)
    except Exception:
        watch = None
    audible = False

    def on_input_volume_meters(data):
        nonlocal audible
        for item in data.inputs:
            if item.get("inputName") == audio and any(
                channel[1] > 0.003 for channel in item.get("inputLevelsMul", []) if len(channel) > 1
            ):
                audible = True

    if watch:
        watch.callback.register(on_input_volume_meters)
    start = dt.datetime.now()
    title = title or (state.conf_name if state else "") or window[3]
    deadline = min(until or dt.datetime.max, start + dt.timedelta(hours=M.CFG["max_duration_hours"]))
    enabled = bool(state and state.mic_on)
    out = None
    try:
        client.start_record()
        try:
            for _ in range(40):
                if client.get_record_status().output_active:
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("OBS не начал запись. Проверьте журнал OBS и папку записей")
            M.set_phase("recording", title=title, start=start.isoformat(), platform=M.PLATFORMS[pk]["name"],
                        mic_on=enabled)
            M.log(f"Запись начата: {title}")
            next_window_check = 0
            while not M.STOP_FLAG.exists() and dt.datetime.now() < deadline:
                if state:
                    state.update()
                    if not state.in_conf:
                        break
                    if state.mic_on != enabled:
                        enabled = state.mic_on
                        M.set_phase("recording", mic_on=enabled)
                        client.set_input_mute(mic, not enabled)
                        client.set_scene_item_enabled(scene, client.get_scene_item_id(scene, mic).scene_item_id, enabled)
                if not client.get_record_status().output_active:
                    raise RuntimeError("OBS прекратил запись. Проверьте папку записей")
                if audible and watch:
                    watch.disconnect()
                    watch = None
                if time.monotonic() >= next_window_check:
                    next_window_check = time.monotonic() + 4
                    current = windows(pk)
                    if not current:
                        if not win32gui.IsWindow(window[2]):
                            break
                    elif current[0][2:] != window[2:]:
                        window = current[0]
                        configure_sources(client, pk, scene, window, enabled)
                time.sleep(1)
        finally:
            if client.get_record_status().output_active:
                out = Path(client.stop_record().output_path)
    finally:
        if watch:
            watch.disconnect()
    if out:
        for _ in range(120):
            if not client.get_record_status().output_active and out.is_file() and out.stat().st_size:
                break
            time.sleep(0.25)
    if not out or not out.is_file() or out.stat().st_size == 0 or client.get_record_status().output_active:
        raise RuntimeError("OBS не сохранил файл записи")
    M.log(f"Файл записи: {out}")
    if not audible:
        notify("OBS не подтвердил наличие звука собеседников. Проверьте запись.", sound=True)
    finished = SavedRecording(out, title, start, dt.datetime.now(), conf_id, M.PLATFORMS[pk]["name"], audible)
    finished.register(local_only=True)
    return finished


@dataclass(frozen=True)
class SavedRecording:
    path: Path
    title: str
    start: dt.datetime
    end: dt.datetime
    conf_id: str
    platform: str
    audible: bool

    def register(self, *, local_only):
        return M.upload_and_register(self.path, self.title, self.start, self.end,
                                     self.conf_id, self.platform, local_only=local_only)


def upload_saved(recording):
    acquire_lock()
    try:
        if recording.register(local_only=False):
            return "Запись загружена в Nextcloud"
        return "MP4 сохранён. Meetrec повторит загрузку, когда Nextcloud будет доступен."
    finally:
        release_lock()


def manual_record(pk, title):
    acquire_lock()
    try:
        M.set_phase("preparing", title=title)
        return record_session(None, title, "", pk=pk)
    finally:
        release_lock()


def configure():
    M.vault = credential
    M.notify = notify
    M.app_running = app_running
    M.open_meeting = open_meeting
    M.acquire_lock = acquire_lock
    M.release_lock = release_lock
    M.record_session = record_session
    M.PLATFORMS["telemost"]["state"] = TelemostState
    M.NC = PrivateNextcloud
    M.copy_link = lambda _link: None
