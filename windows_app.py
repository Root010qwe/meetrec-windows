"""Tray and setup windows for the Windows executable."""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
from queue import Empty, Queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, ttk

from PIL import Image, ImageDraw, ImageTk
import pystray
import win32api
import win32event

import meetrec as M
import windows_backend as backend

TITLE = "Запись встреч"
SHOW_WINDOW_EVENT = "Local\\Meetrec.Windows.ShowWindow"
SETTINGS = M.STATE_DIR / "settings.json"
BG, TEXT, MUTED, ACCENT = "#F3F6FB", "#13243E", "#465975", "#2554D7"
PHASES = {"joining": "Ожидает входа во встречу", "preparing": "Подготавливает OBS",
          "recording": "Идёт запись", "uploading": "Загружает в Nextcloud"}


def indicator(color):
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, 62, 62), radius=17, fill="#192B49")
    draw.ellipse((17, 17, 47, 47), outline="white", width=4)
    draw.ellipse((23, 23, 41, 41), fill=color)
    return image


DEFAULT_LOCAL_DIR = str(M.STATE_DIR / "Recordings")


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def normalize_local_dir(value):
    expanded = os.path.expandvars((value or "").strip()).strip('"')
    path = Path(expanded) if expanded else Path(DEFAULT_LOCAL_DIR)
    if not path.is_absolute():
        raise ValueError("Укажите полный путь к папке для сохранения записей.")
    if path.exists() and not path.is_dir():
        raise ValueError("Путь для сохранения записей должен указывать на папку.")
    return str(path)


def save_settings(data):
    data = dict(data)
    if "local_dir" in data:
        local_dir = normalize_local_dir(data["local_dir"])
        data["local_dir"] = local_dir
        data["registry_local"] = str(Path(local_dir) / "реестр.csv")
    current = read_json(SETTINGS)
    current.update(data)
    updated = SETTINGS.with_suffix(".tmp")
    updated.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    updated.replace(SETTINGS)
    M.CFG.update(data)


class App:
    def __init__(self, root, show_event):
        self.root = root
        self.show_event = show_event
        self.window = None
        self.window_kind = ""
        self.worker = None
        self.actions = Queue()
        self.results = Queue()
        self.status = tk.StringVar(value="Готово к записи")
        self.phase = ""
        self.mic_on = False
        self.detail_at = 0.0
        self.last_retry = dt.datetime.now()
        self.images = {"": indicator("#56C5CD"), "recording": indicator("#F76E79"),
                       "working": indicator("#FFC872")}
        self.window_icon = ImageTk.PhotoImage(self.images[""], master=root)
        root.iconphoto(True, self.window_icon)
        self.setup_styles()
        item, menu = pystray.MenuItem, pystray.Menu
        self.tray = pystray.Icon("Meetrec", self.images[""], TITLE, menu(
            item("Подключиться по ссылке", self.send(self.join_dialog), default=True),
            item("Записать открытую встречу", self.send(self.record_open)),
            item(lambda _: PHASES.get(self.phase, "Готово к записи"), self.send(self.activity_dialog),
                 visible=lambda _: bool(self.worker)),
            item("Остановить / отменить", self.send(self.stop),
                 visible=lambda _: bool(self.worker and self.phase != "uploading")),
            menu.SEPARATOR,
            item("Скопировать ссылку на последнюю загрузку", self.send(self.copy_last)),
            item("Открыть папку записей", self.send(self.open_folder)),
            item("Настройки", self.send(self.settings_dialog)),
            item("Выход", self.send(self.exit)),
        ))
        self.tray_thread = threading.Thread(target=self.run_tray, daemon=True)
        self.tray_thread.start()
        self.root.after(150, self.poll)
        self.root.after(30000, self.retry_tick)
        if not self.ready() and "trueconf_exe" not in read_json(SETTINGS):
            self.settings_dialog(first=True)
        else:
            self.join_dialog()

    def run_tray(self):
        try:
            self.tray.run()
        except Exception as exc:
            M.log(f"Не удалось запустить значок Meetrec: {exc}")

    def send(self, action):
        return lambda _icon, _item: self.actions.put(action)

    def setup_styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure("Muted.TLabel", foreground=MUTED)
        style.configure("TEntry", padding=(9, 8), fieldbackground="white", foreground=TEXT,
                        bordercolor="#ACB9D0", lightcolor="#CDD6E7", darkcolor="#CDD6E7",
                        insertcolor=TEXT)
        style.map("TEntry", bordercolor=[("focus", ACCENT)])
        style.configure("TButton", font=("Segoe UI Semibold", 10), padding=(12, 8),
                        background="#E7EDF8", foreground=TEXT, borderwidth=0)
        style.map("TButton", background=[("active", "#D7E2F8"), ("disabled", "#E7EDF8")])
        style.configure("Primary.TButton", background=ACCENT, foreground="white")
        style.map("Primary.TButton", background=[("disabled", "#D8E0ED"), ("active", "#1C42B2")],
                  foreground=[("disabled", MUTED)])
        style.configure("TCheckbutton", background=BG, foreground=TEXT,
                        font=("Segoe UI", 10), padding=(0, 5))
        style.map("TCheckbutton", background=[("active", BG)])

    def ready(self):
        return backend.cloud_configured() and bool(backend.credential(M.CFG["nextcloud_user_key"])
                                                   and backend.credential(M.CFG["nextcloud_pass_key"]))

    def close_window(self):
        if self.window:
            self.window.destroy()
            self.window = None
            self.window_kind = ""

    def dialog(self, kind, title, caption, *, scrollable=False):
        if self.window_kind == kind:
            self.bring_forward()
            return None
        self.close_window()
        window = self.window = tk.Toplevel(self.root)
        self.window_kind = kind
        window.title(f"{title} · {TITLE}")
        window.minsize(510, 320 if scrollable else 0)
        window.resizable(True, scrollable)
        window.configure(bg=BG)
        window.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        window.bind("<Escape>", lambda _event: self.hide_to_tray())
        window.bind("<Unmap>", self._on_window_unmap)
        head = tk.Frame(window, bg="#192B49", padx=20, pady=12 if scrollable else 17)
        head.pack(fill="x")
        tk.Label(head, text=title, bg="#192B49", fg="white", font=("Segoe UI Semibold", 16 if scrollable else 18)).pack(anchor="w")
        tk.Label(head, text=caption, bg="#192B49", fg="#DCE8FF", justify="left",
                 wraplength=460, font=("Segoe UI", 10)).pack(anchor="w", pady=(2, 0))
        footer = None
        if scrollable:
            footer = ttk.Frame(window, padding=(20, 8, 20, 14))
            footer.pack(side="bottom", fill="x")
            tk.Frame(window, bg="#D8E0ED", height=1).pack(side="bottom", fill="x")
            container = ttk.Frame(window)
            container.pack(side="top", fill="both", expand=True)
            canvas = tk.Canvas(container, bg=BG, highlightthickness=0, bd=0)
            scrollbar = ttk.Scrollbar(container, orient="vertical", command=canvas.yview)
            canvas.configure(yscrollcommand=scrollbar.set)
            scrollbar.pack(side="right", fill="y")
            canvas.pack(side="left", fill="both", expand=True)
            body = ttk.Frame(canvas, padding=(20, 12, 16, 12))
            canvas_window = canvas.create_window((0, 0), window=body, anchor="nw")
            body.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
            canvas.bind("<Configure>", lambda e: canvas.itemconfigure(canvas_window, width=e.width))

            def on_wheel(event):
                if canvas.winfo_exists():
                    delta = -int(event.delta / 120) if event.delta else (1 if event.num == 5 else -1)
                    canvas.yview_scroll(delta or (-1 if event.delta > 0 else 1), "units")

            window.bind("<MouseWheel>", on_wheel)
        else:
            body = ttk.Frame(window, padding=(23, 17, 23, 20))
            body.pack(fill="both", expand=True)

        def place():
            if not window.winfo_exists():
                return
            window.update_idletasks()
            sw, sh = window.winfo_screenwidth(), window.winfo_screenheight()
            max_h = max(360, sh - 96)
            req_w = max(530 if scrollable else 510, window.winfo_reqwidth())
            req_h = window.winfo_reqheight()
            if scrollable:
                req_h = head.winfo_reqheight() + footer.winfo_reqheight() + body.winfo_reqheight() + 10
                height = min(req_h, max_h)
                width = min(max(req_w, 540), sw - 40)
                x = max(12, (sw - width) // 2)
                y = max(8, (sh - height - 48) // 2)
                window.geometry(f"{width}x{height}+{x}+{y}")
            else:
                x = max(12, (sw - window.winfo_width()) // 2)
                y = max(12, (sh - min(req_h, max_h) - 55) // 3)
                window.geometry(f"+{x}+{y}")

        window.after(60, place)
        self.bring_forward()
        return (body, footer) if scrollable else body

    def hide_to_tray(self):
        if not self.window:
            return
        self.close_window()
        self.toast("Meetrec свёрнут в трей. Откройте через значок у часов или запустите Meetrec.exe.")

    def _on_window_unmap(self, event):
        if self.window and event.widget == self.window:
            with contextlib.suppress(tk.TclError):
                if self.window.state() == "iconic":
                    self.root.after_idle(self.hide_to_tray)

    def bring_forward(self):
        window = self.window
        if not window:
            return
        window.deiconify()
        window.lift()
        window.attributes("-topmost", True)
        window.after(240, lambda: window.winfo_exists() and window.attributes("-topmost", False))

    def clipboard(self):
        try:
            return self.root.clipboard_get()
        except tk.TclError:
            return ""

    def join_dialog(self):
        if self.worker or backend.busy():
            self.activity_dialog()
            return
        body = self.dialog("join", "Подключиться по ссылке",
                           "Meetrec откроет встречу и начнёт запись после входа.")
        if body is None:
            return
        window = self.window
        clipboard_link = backend.clipboard_url(self.clipboard())
        url = tk.StringVar(value=clipboard_link)
        note = tk.StringVar()
        ttk.Label(body, text="Ссылка на встречу").pack(anchor="w", pady=(0, 6))
        field = ttk.Entry(body, textvariable=url, width=52)
        self.bind_paste(field)
        field.pack(fill="x")
        ttk.Label(body, textvariable=note, style="Muted.TLabel", wraplength=455).pack(anchor="w", pady=(8, 15))
        row = ttk.Frame(body)
        row.pack(fill="x")
        ttk.Button(row, text="Настройки", command=self.settings_dialog).pack(side="left")
        ttk.Button(row, text="Свернуть в трей", command=self.hide_to_tray).pack(side="right", padx=(8, 0))
        sub_row = ttk.Frame(body)
        sub_row.pack(fill="x", pady=(8, 0))
        ttk.Button(sub_row, text="Записать открытую встречу", command=self.record_open).pack(side="left")
        ttk.Button(sub_row, text="Папка записей", command=self.open_folder).pack(side="left", padx=(6, 0))
        ttk.Button(sub_row, text="Выход", command=self.exit).pack(side="right")

        def join():
            try:
                link = backend.valid_url(url.get())
            except ValueError as exc:
                note.set(str(exc))
                return
            self.close_window()
            self.start("Открываю встречу…", lambda: backend.join_record(link))

        button = ttk.Button(row, text="Подключиться и записать", command=join, style="Primary.TButton")
        button.pack(side="right")

        def update(*_args):
            try:
                link = backend.valid_url(url.get())
            except ValueError:
                note.set("Вставьте ссылку на встречу TrueConf или Яндекс Телемоста.")
                button.state(["disabled"])
            else:
                platform = M.PLATFORMS[backend.platform_of(link)]["name"]
                source = f"Из буфера обмена · {platform}" if link == clipboard_link else f"Встреча в {platform}"
                note.set(source)
                button.state(["!disabled"])

        url.trace_add("write", update)
        update()
        window.bind("<Return>", lambda _event: button.invoke())
        window.after(60, lambda: (button if clipboard_link else field).focus_force() if window.winfo_exists() else None)

    def record_open(self):
        self.start("Ищу открытую встречу…", backend.record_open)

    @staticmethod
    def bind_paste(entry):
        def paste(event):
            # Windows virtual-key code stays V regardless of the active keyboard layout.
            if event.keycode == 86:
                entry.event_generate("<<Paste>>")
                return "break"
        entry.bind("<Control-KeyPress>", paste, add=True)

    def settings_dialog(self, first=False):
        if self.worker:
            self.activity_dialog()
            return
        opened = self.dialog("settings", "Первый запуск" if first else "Настройки",
                             "Проверьте OBS. Nextcloud можно подключить для выгрузки записей.",
                             scrollable=True)
        if opened is None:
            return
        body, footer = opened
        fields = {}
        for key, label, value in (
            ("nextcloud_url", "Адрес Nextcloud", M.CFG["nextcloud_url"]),
            ("nextcloud_root", "Папка для записей в Nextcloud", M.CFG["nextcloud_root"]),
            ("user", "Логин Nextcloud", backend.credential(M.CFG["nextcloud_user_key"]) or ""),
            ("password", "Пароль приложения Nextcloud", ""),
        ):
            ttk.Label(body, text=label).pack(anchor="w", pady=(0, 2))
            entry = ttk.Entry(body, width=54, show="•" if key == "password" else "")
            entry.insert(0, value)
            self.bind_paste(entry)
            entry.pack(fill="x", pady=(0, 6))
            fields[key] = entry
        notes = ttk.Frame(body)
        notes.pack(fill="x")
        ttk.Label(notes, text="Вход TrueConf — в его приложении.", style="Muted.TLabel").pack(side="left")

        def cloud_security():
            try:
                url = backend.nextcloud_url(fields["nextcloud_url"].get())
                os.startfile(url + "/settings/user/security")
            except (ValueError, OSError) as exc:
                status.set(str(exc))

        ttk.Button(notes, text="Где взять пароль Nextcloud", command=cloud_security).pack(side="right")
        microphone = tk.BooleanVar(value=M.CFG.get("mic_alert", False))
        ttk.Checkbutton(body, text="Уведомлять, когда включён мой микрофон",
                        variable=microphone).pack(anchor="w", pady=(3, 4))
        local_dir_path = tk.StringVar(value=M.CFG["local_dir"])
        obs_path = tk.StringVar(value=M.CFG["obs_exe"])
        trueconf_path = tk.StringVar(value=M.CFG["trueconf_exe"])
        telemost_path = tk.StringVar(value=M.CFG["telemost_exe"])

        def dir_field(label, variable):
            ttk.Label(body, text=label).pack(anchor="w", pady=(0, 2))
            picker = ttk.Frame(body)
            picker.pack(fill="x", pady=(0, 6))
            entry = ttk.Entry(picker, textvariable=variable)
            self.bind_paste(entry)
            entry.pack(side="left", fill="x", expand=True)

            def choose():
                current = os.path.expandvars(variable.get().strip())
                initial = current if current and Path(current).is_dir() else DEFAULT_LOCAL_DIR
                path = filedialog.askdirectory(parent=self.window, title=label, initialdir=initial)
                if path:
                    variable.set(str(Path(path)))

            ttk.Button(picker, text="Выбрать…", command=choose).pack(side="right", padx=(6, 0))

        def exe_field(label, variable, filetypes):
            ttk.Label(body, text=label).pack(anchor="w", pady=(0, 2))
            picker = ttk.Frame(body)
            picker.pack(fill="x", pady=(0, 6))
            entry = ttk.Entry(picker, textvariable=variable)
            self.bind_paste(entry)
            entry.pack(side="left", fill="x", expand=True)

            def choose():
                path = filedialog.askopenfilename(parent=self.window, title=label, filetypes=filetypes)
                if path:
                    variable.set(path)

            ttk.Button(picker, text="Выбрать…", command=choose).pack(side="right", padx=(6, 0))

        dir_field("Папка для сохранения видео на компьютере", local_dir_path)
        if M.CFG["obs_exe"] or not backend.obs_exe():
            exe_field("Путь к obs64.exe", obs_path, [("OBS Studio", "obs64.exe"), ("Приложения", "*.exe")])
        exe_field("Путь к TrueConf.exe (необязательно)", trueconf_path,
                  [("TrueConf", ("TrueConf.exe", "TrueConf Client.exe")), ("Приложения", "*.exe")])
        exe_field("Путь к YandexTelemost.exe (необязательно)", telemost_path,
                  [("Телемост", "YandexTelemost.exe"), ("Приложения", "*.exe")])
        status = tk.StringVar()
        ttk.Label(footer, textvariable=status, style="Muted.TLabel", wraplength=480).pack(fill="x", pady=(0, 6))
        row = ttk.Frame(footer)
        row.pack(fill="x")
        window = self.window

        def run_check(fn, callback=None):
            def work():
                try:
                    result = fn()
                except Exception as exc:
                    self.actions.put(lambda error=str(exc): finish(error, False))
                else:
                    self.actions.put(lambda: finish(result, True))

            def finish(text, ok):
                self.worker = None
                if window.winfo_exists():
                    window.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
                    window.bind("<Escape>", lambda _event: self.hide_to_tray())
                    for control in buttons:
                        control.state(["!disabled"])
                    status.set(text)
                    if ok and callback:
                        callback()

            status.set("Проверяю подключение…")
            for control in buttons:
                control.state(["disabled"])
            window.protocol("WM_DELETE_WINDOW", lambda: None)
            window.bind("<Escape>", lambda _event: "break")
            self.worker = threading.Thread(target=work, daemon=True)
            self.worker.start()

        def trueconf():
            try:
                backend.open_trueconf(trueconf_path.get().strip())
            except (RuntimeError, ValueError, OSError) as exc:
                status.set(str(exc))

        def telemost():
            try:
                backend.open_telemost(telemost_path.get().strip())
            except (RuntimeError, ValueError, OSError) as exc:
                status.set(str(exc))

        def check_obs():
            save_settings({"obs_exe": obs_path.get().strip()})
            run_check(backend.prepare_obs)

        def save():
            address = fields["nextcloud_url"].get().strip()
            folder = fields["nextcloud_root"].get().strip(" /")
            data = {"nextcloud_url": "", "nextcloud_root": "", "mic_alert": microphone.get(),
                    "local_dir": local_dir_path.get(),
                    "obs_exe": obs_path.get().strip(), "trueconf_exe": trueconf_path.get().strip(),
                    "telemost_exe": telemost_path.get().strip()}

            def commit():
                try:
                    Path(data["local_dir"]).mkdir(parents=True, exist_ok=True)
                    if address:
                        backend.save_credential(M.CFG["nextcloud_user_key"], user)
                        backend.save_credential(M.CFG["nextcloud_pass_key"], password)
                    save_settings(data)
                except (OSError, ValueError, backend.pywintypes.error) as exc:
                    status.set(f"Не удалось сохранить настройки: {exc}")
                    return
                self.close_window()
                self.toast("Настройки сохранены")
                self.join_dialog()

            try:
                data["local_dir"] = normalize_local_dir(data["local_dir"])
                Path(data["local_dir"]).mkdir(parents=True, exist_ok=True)
                for pk in ("trueconf", "telemost"):
                    if path := data[f"{pk}_exe"]:
                        backend.validate_client_exe(path, pk)
                if not address and not folder:
                    commit()
                    return
                url = backend.nextcloud_url(address)
                user = fields["user"].get().strip()
                password = fields["password"].get()
                if not password and url == M.CFG["nextcloud_url"] and user == backend.credential(M.CFG["nextcloud_user_key"]):
                    password = backend.credential(M.CFG["nextcloud_pass_key"])
                if not folder or any(part in {"", ".", ".."} for part in folder.split("/")) or not user or not password:
                    raise ValueError("Укажите папку, логин и пароль приложения Nextcloud.")
            except (ValueError, OSError) as exc:
                status.set(str(exc))
                return
            data.update(nextcloud_url=url, nextcloud_root=folder)

            def check_cloud():
                client = backend.PrivateNextcloud(url, user, password)
                try:
                    visible = client.exists(folder)
                except RuntimeError as exc:
                    if "→ 401" in str(exc):
                        raise RuntimeError("Nextcloud отклонил логин или пароль приложения. Проверьте UID и создайте пароль в разделе «Безопасность».") from None
                    if "→ 403" in str(exc):
                        raise RuntimeError("У вашей учётной записи нет доступа к папке Nextcloud.") from None
                    raise
                if not visible:
                    raise RuntimeError("Папка Nextcloud недоступна. Проверьте название и права.")
                return "Папка Nextcloud доступна"

            run_check(check_cloud, commit)

        buttons = [ttk.Button(row, text=label, command=action, style=style) for label, action, style in (
            ("Открыть TrueConf", trueconf, "TButton"),
            ("Открыть Телемост", telemost, "TButton"),
            ("Подготовить OBS", check_obs, "TButton"),
        )]
        for button in buttons:
            button.pack(side="left", padx=(0, 6))
        bottom_row = ttk.Frame(footer)
        bottom_row.pack(fill="x", pady=(8, 0))
        ttk.Button(bottom_row, text="Свернуть в трей", command=self.hide_to_tray).pack(side="left")
        save_button = ttk.Button(bottom_row, text="Проверить и сохранить", command=save, style="Primary.TButton")
        save_button.pack(side="right")
        buttons.append(save_button)
        window.bind("<Return>", lambda _event: save_button.invoke())

    def start(self, label, fn, *, quiet=False):
        if self.worker or backend.busy():
            if not quiet:
                self.activity_dialog()
            return
        self.status.set(label)
        self.phase = "preparing"
        self.tray.update_menu()

        def work():
            try:
                self.results.put((fn(), False, quiet))
            except Exception as exc:
                M.log(f"Windows: {exc}")
                self.results.put((str(exc), True, quiet))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()
        if not quiet:
            self.activity_dialog()

    def activity_dialog(self):
        if self.window_kind == "settings" and self.worker and not self.phase:
            self.bring_forward()
            return
        body = self.dialog("activity", "Запись встречи", "Ход записи и загрузки")
        if body is None:
            return
        ttk.Label(body, textvariable=self.status, wraplength=445).pack(fill="x", pady=(0, 15))
        ttk.Button(body, text="Свернуть в трей", command=self.hide_to_tray).pack(side="right")
        ttk.Button(body, text="Остановить / отменить", command=self.stop).pack(side="right", padx=(0, 8))

    def stop(self):
        if self.phase != "uploading" and backend.busy():
            M.STOP_FLAG.touch()
            self.status.set("Останавливаю…")

    def toast(self, text):
        if self.tray.visible:
            self.tray.notify(text, TITLE)

    def upload_choice(self, recording):
        caption = "MP4 и запись в реестре сохранены на компьютере."
        if not recording.audible:
            caption += " Проверьте звук собеседников в файле."
        ready = self.ready()
        title = "Загрузить запись в Nextcloud?" if ready else "Запись сохранена"
        body = self.dialog("upload", title, caption)
        if body is None:
            return
        title = recording.title or recording.path.name
        ttk.Label(body, text=title, wraplength=450).pack(fill="x", pady=(0, 7))
        destination = f"Папка Nextcloud: {M.CFG['nextcloud_root']}" if ready else str(recording.path)
        ttk.Label(body, text=destination, style="Muted.TLabel", wraplength=450).pack(fill="x", pady=(0, 14))
        row = ttk.Frame(body)
        row.pack(fill="x")
        local = ttk.Button(row, text="Только на компьютере", command=self.close_window)
        local.pack(side="left")
        local.focus_set()
        if not ready:
            ttk.Button(row, text="Открыть папку записей", command=self.open_folder).pack(side="right")
            return

        def upload():
            self.close_window()
            self.start("Загружаю запись…", lambda: backend.upload_saved(recording))

        button = ttk.Button(row, text="Загрузить в Nextcloud", command=upload, style="Primary.TButton")
        button.pack(side="right")

    def poll(self):
        if win32event.WaitForSingleObject(self.show_event, 0) == win32event.WAIT_OBJECT_0:
            if self.window:
                self.bring_forward()
            else:
                self.join_dialog()
        while True:
            try:
                action = self.actions.get_nowait()
            except Empty:
                break
            action()
        try:
            text, failed, quiet = self.results.get_nowait()
        except Empty:
            pass
        else:
            self.worker = None
            self.phase = ""
            self.mic_on = False
            recording = text if isinstance(text, backend.SavedRecording) else None
            self.status.set("Запись сохранена на компьютере" if recording else text or "Готово к записи")
            self.tray.title = TITLE
            self.tray.icon = self.images[""]
            self.tray.update_menu()
            if recording:
                self.upload_choice(recording)
            elif text and (not quiet or failed):
                self.toast(text)
        now = dt.datetime.now().timestamp()
        if self.phase and now - self.detail_at >= 0.7:
            self.detail_at = now
            self.update_activity()
        self.root.after(150, self.poll)

    def update_activity(self):
        data = read_json(M.CURRENT)
        phase = data.get("phase")
        if phase not in PHASES:
            return
        changed = phase != self.phase
        self.phase = phase
        status = PHASES[phase]
        if phase == "recording":
            elapsed = max(0, int((dt.datetime.now() - dt.datetime.fromisoformat(data["start"])).total_seconds()))
            status += f" · {elapsed // 60:02}:{elapsed % 60:02}"
            active = bool(data.get("mic_on"))
            if M.CFG.get("mic_alert") and active and not self.mic_on:
                self.toast("Ваш микрофон включён")
            self.mic_on = active
            if M.CFG.get("mic_alert") and active:
                status += " · микрофон включён"
        elif phase == "uploading":
            status += f" · {data.get('progress', 0)}%"
        if M.STOP_FLAG.exists() and phase != "uploading":
            status = "Останавливаю…"
        self.status.set(status)
        if self.tray.title != status:
            self.tray.title = status
        if changed:
            self.tray.icon = self.images["recording" if phase == "recording" else "working"]
            self.tray.update_menu()

    def open_folder(self):
        path = M.X(M.CFG["local_dir"])
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def copy_last(self):
        link = read_json(M.LAST).get("link") or next(
            (row["Публичная ссылка"] for row in M.reg_load() if row["Публичная ссылка"]), "")
        if link:
            self.root.clipboard_clear()
            self.root.clipboard_append(link)
            self.toast("Ссылка на запись скопирована")
        else:
            self.toast("Загруженных записей пока нет")

    def retry_tick(self):
        now = dt.datetime.now()
        if not self.worker and not self.window and (now - self.last_retry).total_seconds() >= 300 and self.ready():
            self.last_retry = now
            if any(M.retryable_upload(row) for row in M.reg_load()):
                self.start("Повторяю загрузку…", retry_files, quiet=True)
        self.root.after(30000, self.retry_tick)

    def exit(self):
        if self.worker or backend.busy():
            self.toast("Дождитесь сохранения записи или остановите её через меню.")
            return
        self.tray.stop()
        self.root.destroy()


def retry_files():
    backend.acquire_lock()
    try:
        M.cmd_retry(None)
    finally:
        backend.release_lock()


def run_cli():
    import argparse
    parser = argparse.ArgumentParser(prog="Meetrec")
    sub = parser.add_subparsers(dest="command", required=True)
    join = sub.add_parser("join")
    join.add_argument("url")
    record = sub.add_parser("record")
    record.add_argument("--platform", choices=("trueconf", "telemost"))
    record.add_argument("--title", default="")
    sub.add_parser("stop")
    args = parser.parse_args()
    with M.LOG.open("a", encoding="utf-8") as log, contextlib.redirect_stderr(log):
        try:
            if args.command == "join":
                backend.join_record(args.url)
            elif args.command == "record":
                backend.manual_record(args.platform, args.title) if args.platform else backend.record_open()
            elif backend.busy():
                M.STOP_FLAG.touch()
        except Exception as exc:
            M.log(f"Windows: {exc}")
            return 1
    return 0


def main():
    backend.configure()
    if len(sys.argv) > 1:
        return run_cli()
    show_event = win32event.CreateEvent(None, False, False, SHOW_WINDOW_EVENT)
    handle = win32event.CreateMutex(None, True, "Local\\Meetrec.Windows.UI")
    try:
        if win32api.GetLastError() == 183:
            win32event.SetEvent(show_event)
            return 0
        root = tk.Tk()
        root.withdraw()
        root.report_callback_exception = lambda _, value, __: M.log(f"Windows UI: {value}")
        App(root, show_event)
        M.log("Значок Meetrec запущен")
        root.mainloop()
        return 0
    finally:
        handle.Close()
        show_event.Close()


if __name__ == "__main__":
    sys.exit(main())
