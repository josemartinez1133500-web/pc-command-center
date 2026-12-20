"""
PC Command Center - the desktop app (its own window, no browser) and the desktop widget.

    pythonw app.pyw            open the app window
    pythonw app.pyw --widget   open just the desktop widget

Only one copy runs: opening it again brings the existing window to the front.
The monitoring itself runs in the background service (hub.py), so closing these windows never stops it.
"""
import ctypes, json, os, socket, subprocess, sys, threading, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HUB = "http://localhost:8790"
ICON = os.path.join(HERE, "hub.ico")
WIDGET_CFG = os.path.join(HERE, "widget.json")
IPC_PORT = 8791
IS_WIN = os.name == "nt"
NOWIN = 0x08000000 if IS_WIN else 0
TITLE, WTITLE = "PC Command Center", "PC Command Center Widget"
WIDGET_W, WIDGET_H = 340, 486


def log(*a):
    try:
        with open(os.path.join(HERE, "app.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a) + "\n")
    except Exception:
        pass


def hub_up():
    try:
        urllib.request.urlopen(HUB + "/api/summary", timeout=4).read()
        return True
    except Exception:
        return False


def ensure_hub(wait=25):
    if hub_up():
        return True
    if IS_WIN:
        subprocess.run(["schtasks", "/run", "/tn", "PC Command Center"], creationflags=NOWIN, capture_output=True)
        subprocess.run(["schtasks", "/run", "/tn", "PC Command Center - Sensors"], creationflags=NOWIN, capture_output=True)
    t = time.time()
    while time.time() - t < wait:
        if hub_up():
            return True
        time.sleep(0.7)
    return False


# ------------------------------------------------------------ one copy only
def tell_running_copy(cmd):
    try:
        with socket.create_connection(("127.0.0.1", IPC_PORT), timeout=1.5) as s:
            s.sendall(cmd.encode())
        return True
    except OSError:
        return False


def load_wcfg():
    try:
        with open(WIDGET_CFG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_wcfg(**kw):
    c = load_wcfg()
    c.update(kw)
    try:
        with open(WIDGET_CFG, "w", encoding="utf-8") as f:
            json.dump(c, f)
    except Exception:
        pass


LOADING = """<!DOCTYPE html><html><body style="margin:0;background:#07090f;color:#e9eef6;font:15px 'Segoe UI',system-ui;
display:grid;place-items:center;height:100vh"><div style="text-align:center"><div style="width:30px;height:30px;border:3px solid #2a3446;
border-top-color:#8b6cff;border-radius:50%;margin:0 auto 16px;animation:s 1s linear infinite"></div><b>Starting PC Command Center…</b>
<div style="color:#9aa5b7;margin-top:6px;font-size:13px">{msg}</div></div><style>@keyframes s{to{transform:rotate(360deg)}}</style></body></html>"""


def startup_lnk():
    return os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup", "PC Command Center Widget.lnk")


class Api:
    """Called from the pages (window.pywebview.api.*). Underscore names are not exposed."""

    def __init__(self):
        self._main = None
        self._widget = None
        self._lock = threading.Lock()

    # --- windows
    def open_main(self):
        with self._lock:
            w = self._main
            if w is None:
                import webview
                self._main = webview.create_window(TITLE, HUB, js_api=self, width=1600, height=980, min_size=(1100, 700),
                                                   background_color="#07090f", text_select=True)
                self._main.events.closed += lambda: setattr(self, "_main", None)
                return True
        try:
            w.show()
            w.restore()
            _front(TITLE)
        except Exception as e:
            log("open_main", e)
        return True

    def open_widget(self):
        with self._lock:
            if self._widget is not None:
                try:
                    self._widget.show()
                    _front(WTITLE)
                except Exception:
                    pass
                return True
            import webview
            c = load_wcfg()
            x, y = c.get("x"), c.get("y")
            try:
                scr = webview.screens[0]
                sw, sh = scr.width, scr.height
            except Exception:
                sw, sh = 1920, 1080
            if x is None or y is None or not (0 <= x <= sw - 60 and 0 <= y <= sh - 60):
                x, y = sw - WIDGET_W - 24, max(20, sh - WIDGET_H - 70)
            self._widget = webview.create_window(WTITLE, HUB + "/widget", js_api=self, width=WIDGET_W, height=WIDGET_H,
                                                 x=x, y=y, resizable=False, frameless=True, easy_drag=False,
                                                 on_top=bool(c.get("on_top", True)), background_color="#0b0f17")
            w = self._widget
            w.events.closed += lambda: setattr(self, "_widget", None)
            w.events.moved += _debounced_save()
            w.events.shown += lambda: threading.Thread(target=_style_widget, daemon=True).start()
            save_wcfg(open=True)
        return True

    def close_widget(self):
        w = self._widget
        save_wcfg(open=False)
        if w:
            w.destroy()
        return True

    def toggle_widget(self):
        return self.close_widget() if self._widget else self.open_widget()

    def widget_open(self):
        return self._widget is not None

    # --- settings shown in the widget
    def get_prefs(self):
        c = load_wcfg()
        return {"on_top": bool(c.get("on_top", True)), "autostart": os.path.exists(startup_lnk())}

    def set_on_top(self, on):
        save_wcfg(on_top=bool(on))
        if self._widget:
            self._widget.on_top = bool(on)
        return True

    def set_autostart(self, on):
        """Show the widget automatically when you sign in to Windows."""
        lnk = startup_lnk()
        try:
            if not on:
                if os.path.exists(lnk):
                    os.remove(lnk)
                return False
            ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:L);$s.TargetPath=$env:T;"
                  "$s.Arguments=$env:A;$s.WorkingDirectory=$env:D;$s.IconLocation=$env:I;$s.Save()")
            env = dict(os.environ, L=lnk, T=sys.executable, A=f'"{os.path.join(HERE, "app.pyw")}" --widget', D=HERE, I=ICON + ",0")
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env, creationflags=NOWIN, capture_output=True, timeout=20)
        except Exception as e:
            log("autostart", e)
        return os.path.exists(lnk)


API = Api()
_save_timer = [None]


def _debounced_save():
    def on_move(*a):
        if len(a) >= 2:
            x, y = a[-2], a[-1]
            t = _save_timer[0]
            if t:
                t.cancel()
            _save_timer[0] = threading.Timer(0.6, lambda: save_wcfg(x=int(x), y=int(y)))
            _save_timer[0].start()
    return on_move


def _hwnd(title):
    if not IS_WIN:
        return 0
    return ctypes.windll.user32.FindWindowW(None, title)


def _front(title):
    h = _hwnd(title)
    if h:
        ctypes.windll.user32.ShowWindow(h, 9)  # SW_RESTORE
        ctypes.windll.user32.SetForegroundWindow(h)


def _style_widget():
    """Rounded Windows 11 corners, and keep the widget off the taskbar (it's a widget, not a window)."""
    if not IS_WIN:
        return
    time.sleep(0.3)
    h = _hwnd(WTITLE)
    if not h:
        return
    try:
        pref = ctypes.c_int(2)  # DWMWCP_ROUND
        ctypes.windll.dwmapi.DwmSetWindowAttribute(h, 33, ctypes.byref(pref), 4)
    except Exception:
        pass
    try:
        u = ctypes.windll.user32
        u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        ex = u.GetWindowLongPtrW(h, -20)
        u.ShowWindow(h, 0)
        u.SetWindowLongPtrW(h, -20, (ex | 0x80) & ~0x40000)  # WS_EX_TOOLWINDOW, not WS_EX_APPWINDOW
        u.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE
    except Exception as e:
        log("style", e)


def ipc_server():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", IPC_PORT))
    srv.listen(5)
    while True:
        c, _ = srv.accept()
        try:
            cmd = c.recv(64).decode(errors="ignore").strip()
        finally:
            c.close()
        try:
            (API.open_widget if cmd == "widget" else API.open_main)()
        except Exception as e:
            log("ipc", e)


def browser_fallback():
    """No built-in web engine available: open Chrome/Edge in app mode like before."""
    ensure_hub()
    cands = [os.path.expandvars(p) for p in (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                                            r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
                                            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
                                            r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
                                            r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe")]
    b = next((c for c in cands if os.path.exists(c)), None)
    if b:
        subprocess.Popen([b, "--app=" + HUB, "--window-size=1600,980"])
    else:
        os.startfile(HUB)


def main():
    want = "widget" if "--widget" in sys.argv else "main"
    if tell_running_copy(want):
        return
    try:
        import webview
    except Exception as e:
        log("pywebview not available:", repr(e))
        return browser_fallback()
    if IS_WIN:
        try:  # its own taskbar button and icon, separate from Python
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PCCommandCenter.App")
        except Exception:
            pass
    threading.Thread(target=ipc_server, daemon=True).start()

    up = hub_up()
    if want == "widget":
        if not up:
            ensure_hub()
        API.open_widget()
    else:
        API._main = webview.create_window(TITLE, HUB if up else None, html=None if up else LOADING.replace("{msg}", "Waking up the background service"),
                                          js_api=API, width=1600, height=980, min_size=(1100, 700),
                                          background_color="#07090f", text_select=True)
        API._main.events.closed += lambda: setattr(API, "_main", None)
        if load_wcfg().get("open"):
            API.open_widget()

    def after_start():
        if want == "main" and not up:
            ok = ensure_hub()
            if API._main:
                if ok:
                    API._main.load_url(HUB)
                else:
                    API._main.load_html(LOADING.replace("{msg}", "The background service didn't start. Run install.bat again, or restart your PC."))

    storage = os.path.join(HERE, "webdata")
    try:
        webview.start(after_start, private_mode=False, storage_path=storage, icon=ICON, gui="edgechromium" if IS_WIN else None)
    except Exception as e:
        log("webview failed:", repr(e))
        browser_fallback()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        log(traceback.format_exc())
        raise
