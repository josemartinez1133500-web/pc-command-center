#!/usr/bin/env python3
"""
Game Boost - one-click latency & memory booster for Windows gaming.

What a boost does (all undone by "Stop boost", or automatically when the game closes):
  * game process -> High priority (never Realtime: that can starve mouse/keyboard input)
  * background apps -> Below Normal priority (anti-cheat, audio, controller/mouse software and
    voice chat are never touched - see config.json "never_touch")
  * frees RAM: trims background apps' working sets and clears the Windows standby list
    (the game's own memory is never touched)
  * power plan -> Ultimate/High Performance (restored afterwards)
It never reads, writes or injects into the game, so it's invisible to anti-cheat.
"""
import argparse, ctypes, json, os, platform, re, secrets, subprocess, sys, threading, time, urllib.parse
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

try:
    import psutil
except ImportError:
    psutil = None

HERE = os.path.dirname(os.path.abspath(__file__))
IS_WIN = platform.system() == "Windows"
NOWIN = 0x08000000 if IS_WIN else 0
TOKEN = os.environ.get("PCHUB_TOKEN") or secrets.token_hex(16)
STATE_FILE = os.path.join(HERE, "boost_state.json")


LOG_FILE = os.path.join(HERE, "gameboost.log")


def log(*a):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    if sys.stderr:
        print(line, file=sys.stderr)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 512 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".old")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_cfg():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8-sig") as f:
        c = json.load(f)
    c["games"] = {k.lower(): v for k, v in c["games"].items() if not k.startswith("_")}
    c["never"] = {n.lower() for n in c["never_touch"]["names"]}
    return c


CFG = load_cfg()


def save_cfg_keys(**kw):
    path = os.path.join(HERE, "config.json")
    with open(path, encoding="utf-8-sig") as f:
        raw = json.load(f)
    raw.update(kw)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    CFG.update(kw)


def run(args, timeout=20):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, creationflags=NOWIN, errors="replace")
        return r.returncode == 0, (r.stdout or "") + (r.stderr or "")
    except Exception as e:
        return False, str(e)


# ============================================================ Windows API helpers
if IS_WIN:
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    psapi.EmptyWorkingSet.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.LookupPrivilegeValueW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]
    adv.AdjustTokenPrivileges.argtypes = [wintypes.HANDLE, wintypes.BOOL, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    u32.GetForegroundWindow.restype = wintypes.HWND
    u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.EnumDisplaySettingsW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    ntdll.NtSetSystemInformation.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

    class TOKEN_PRIVILEGES(ctypes.Structure):
        _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Luid", LUID), ("Attributes", wintypes.DWORD)]

    def enable_privilege(name):
        tok = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0020 | 0x0008, ctypes.byref(tok)):
            return False
        luid = LUID()
        if not adv.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
            k32.CloseHandle(tok)
            return False
        tp = TOKEN_PRIVILEGES(1, luid, 0x2)
        adv.AdjustTokenPrivileges(tok, False, ctypes.byref(tp), 0, None, None)
        ok = ctypes.get_last_error() == 0
        k32.CloseHandle(tok)
        return ok

    class DEVMODE(ctypes.Structure):
        _fields_ = [("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD),
                    ("dmDriverVersion", wintypes.WORD), ("dmSize", wintypes.WORD), ("dmDriverExtra", wintypes.WORD),
                    ("dmFields", wintypes.DWORD), ("dmPositionX", wintypes.LONG), ("dmPositionY", wintypes.LONG),
                    ("dmDisplayOrientation", wintypes.DWORD), ("dmDisplayFixedOutput", wintypes.DWORD),
                    ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short),
                    ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short), ("dmFormName", wintypes.WCHAR * 32),
                    ("dmLogPixels", wintypes.WORD), ("dmBitsPerPel", wintypes.DWORD), ("dmPelsWidth", wintypes.DWORD),
                    ("dmPelsHeight", wintypes.DWORD), ("dmDisplayFlags", wintypes.DWORD),
                    ("dmDisplayFrequency", wintypes.DWORD), ("dmICMMethod", wintypes.DWORD),
                    ("dmICMIntent", wintypes.DWORD), ("dmMediaType", wintypes.DWORD), ("dmDitherType", wintypes.DWORD),
                    ("dmReserved1", wintypes.DWORD), ("dmReserved2", wintypes.DWORD),
                    ("dmPanningWidth", wintypes.DWORD), ("dmPanningHeight", wintypes.DWORD)]


def trim_process(pid):
    """Ask Windows to move a background app's idle memory out of RAM (it reloads what it needs)."""
    if not IS_WIN:
        return False
    h = k32.OpenProcess(0x0100 | 0x0400, False, pid)  # SET_QUOTA | QUERY_INFORMATION
    if not h:
        return False
    try:
        return bool(psapi.EmptyWorkingSet(h))
    finally:
        k32.CloseHandle(h)


def purge_standby():
    """Clear the standby list (cached memory) - the same thing ISLC / RAMMap do."""
    if not IS_WIN:
        return False
    enable_privilege("SeProfileSingleProcessPrivilege")
    cmd = ctypes.c_int(4)  # MemoryPurgeStandbyList
    return ntdll.NtSetSystemInformation(80, ctypes.byref(cmd), ctypes.sizeof(cmd)) == 0


def refresh_rates():
    """(current Hz, best Hz available at the current resolution) for the main display."""
    if not IS_WIN:
        return None, None
    dm = DEVMODE()
    dm.dmSize = ctypes.sizeof(DEVMODE)
    if not u32.EnumDisplaySettingsW(None, 0xFFFFFFFF, ctypes.byref(dm)):
        return None, None
    cur, w, h = dm.dmDisplayFrequency, dm.dmPelsWidth, dm.dmPelsHeight
    best, i = cur, 0
    while True:
        m = DEVMODE()
        m.dmSize = ctypes.sizeof(DEVMODE)
        if not u32.EnumDisplaySettingsW(None, i, ctypes.byref(m)):
            break
        if m.dmPelsWidth == w and m.dmPelsHeight == h:
            best = max(best, m.dmDisplayFrequency)
        i += 1
    return cur, best


def foreground_fullscreen():
    """PID of the app in front if it covers the whole screen (= probably a game)."""
    if not IS_WIN:
        return None
    hwnd = u32.GetForegroundWindow()
    if not hwnd:
        return None
    r = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    sw, sh = u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)
    if r.left > 0 or r.top > 0 or (r.right - r.left) < sw or (r.bottom - r.top) < sh:
        return None
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value or None


def reg_get(hive, path, name, default=None):
    if not IS_WIN:
        return default
    import winreg as w
    try:
        with w.OpenKey(hive, path, 0, w.KEY_READ | w.KEY_WOW64_64KEY) as k:
            return w.QueryValueEx(k, name)[0]
    except OSError:
        return default


def reg_set(hive, path, name, value, kind=None):
    import winreg as w
    kind = kind if kind is not None else (w.REG_DWORD if isinstance(value, int) else w.REG_SZ)
    with w.CreateKeyEx(hive, path, 0, w.KEY_SET_VALUE | w.KEY_WOW64_64KEY) as k:
        w.SetValueEx(k, name, 0, kind, value)


def reg_del_tree(hive, path):
    import winreg as w
    try:
        w.DeleteKeyEx(hive, path, w.KEY_WOW64_64KEY, 0)
    except OSError:
        pass


# ============================================================ power plans
ULTIMATE = "e9a42b02-d5df-448d-aa00-03f14749eb61"
HIGH = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"


def active_plan():
    ok, out = run(["powercfg", "/getactivescheme"])
    m = re.search(r"([0-9a-f-]{36})\s*\((.*)\)", out, re.I)
    return (m.group(1), m.group(2)) if m else (None, None)


def plans():
    ok, out = run(["powercfg", "/list"])
    return [(m.group(1), m.group(2)) for m in re.finditer(r"([0-9a-f-]{36})\s*\((.*?)\)", out, re.I)]


def perf_plan():
    """GUID of an Ultimate Performance plan (created if missing), else High performance."""
    for g, n in plans():
        if re.search(r"ultimate|ultimative|optimale", n, re.I):
            return g, n
    ok, out = run(["powercfg", "-duplicatescheme", ULTIMATE])
    m = re.search(r"([0-9a-f-]{36})", out, re.I)
    if ok and m:
        return m.group(1), "Ultimate Performance"
    return HIGH, "High performance"


# ============================================================ live sampling
PROCS = {}  # pid -> psutil.Process (kept so cpu_percent works)
SELF_USER = None
HIST = deque(maxlen=300)  # 10 min @ 2 s
PING = deque(maxlen=60)
LAST_FS = {"pid": None, "ts": 0}
LIVE = {"procs": [], "mem": {}, "cpu": 0, "game": None, "refresh": (None, None), "net": {}}
CORES = psutil.cpu_count() if psutil else 1


def is_never(name):
    return (name or "").lower() in CFG["never"]


GAME_PATTERNS = [(r"^fc\d{2}(_trial)?\.exe$", lambda m: "EA SPORTS FC " + re.findall(r"\d+", m)[0]),
                 (r"^fifa\d{2}\.exe$", lambda m: "FIFA " + re.findall(r"\d+", m)[0]),
                 (r"^bf\d+\.exe$", lambda m: "Battlefield"),
                 (r"^cod(\d+)?(_sp|_mp|hq)?\.exe$", lambda m: "Call of Duty"),
                 (r"^modernwarfare\.exe$|^blackops\d*\.exe$", lambda m: "Call of Duty")]


def game_name(lname):
    n = CFG["games"].get(lname)
    if n:
        return n
    for pat, f in GAME_PATTERNS:
        if re.match(pat, lname):
            return f(lname)
    return None


def add_game(exe, name):
    path = os.path.join(HERE, "config.json")
    with open(path, encoding="utf-8-sig") as f:
        raw = json.load(f)
    raw.setdefault("games", {})[exe] = name
    with open(path, "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    CFG["games"][exe.lower()] = name


def sample():
    global SELF_USER
    if not psutil:
        return
    if SELF_USER is None:
        try:
            SELF_USER = psutil.Process(os.getpid()).username()
        except Exception:
            SELF_USER = ""
    vm = psutil.virtual_memory()
    LIVE["mem"] = {"total": vm.total, "used": vm.total - vm.available, "avail": vm.available,
                   "pct": vm.percent, "free_pct": 100 * vm.available / vm.total}
    LIVE["cpu"] = psutil.cpu_percent()
    rows, alive = [], set()
    game = None
    fs = foreground_fullscreen()
    for p in psutil.process_iter(["name", "username"]):
        pid = p.pid
        alive.add(pid)
        if pid not in PROCS:
            PROCS[pid] = p
            try:
                p.cpu_percent(None)
            except Exception:
                pass
            continue
        pp = PROCS[pid]
        try:
            name = p.info["name"] or ""
            mi = pp.memory_info()
            cpu = pp.cpu_percent(None) / CORES
        except Exception:
            continue
        lname = name.lower()
        mine = (p.info.get("username") or "") == SELF_USER
        known = game_name(lname)
        if known or (fs == pid and lname not in CFG["never"] and mine and lname not in BROWSERS):
            if not game or (known and not game.get("known")) or mi.rss > game["mem"]:
                game = {"pid": pid, "exe": name, "name": known or re.sub(r"\.exe$", "", name, flags=re.I),
                        "mem": mi.rss, "cpu": cpu, "known": bool(known)}
        if mi.rss > 40 * 2**20 and pid != os.getpid():
            try:
                pr = pp.nice() if IS_WIN else None
            except Exception:
                pr = None
            rows.append({"pid": pid, "name": name, "mem": mi.rss, "cpu": cpu, "mine": mine, "priority": PRIO_NAME.get(pr, "Normal"),
                         "protected": is_never(name) or not mine})
    for pid in list(PROCS):
        if pid not in alive:
            PROCS.pop(pid, None)
    if game:
        try:
            game["priority"] = PRIO_NAME.get(PROCS[game["pid"]].nice(), "?") if IS_WIN else "Normal"
        except Exception:
            game["priority"] = "Protected"
    rows.sort(key=lambda r: -r["mem"])
    LIVE["procs"] = rows[:40]
    LIVE["game"] = game
    ok_ping = [x for x in PING if x is not None]
    jit = sum(abs(a - b) for a, b in zip(ok_ping, ok_ping[1:])) / max(1, len(ok_ping) - 1) if len(ok_ping) > 2 else None
    LIVE["net"] = {"ping": ok_ping[-1] if ok_ping else None, "jitter": jit,
                   "loss": 100 * (len(PING) - len(ok_ping)) / len(PING) if PING else None}
    HIST.append({"ts": time.time(), "mem": LIVE["mem"]["pct"], "cpu": LIVE["cpu"], "ping": LIVE["net"]["ping"],
                 "boost": 1 if BOOST["active"] else 0})


BROWSERS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "applicationframehost.exe"}
PRIO_NAME = {}
if IS_WIN and psutil:
    PRIO_NAME = {psutil.IDLE_PRIORITY_CLASS: "Low", psutil.BELOW_NORMAL_PRIORITY_CLASS: "Below normal",
                 psutil.NORMAL_PRIORITY_CLASS: "Normal", psutil.ABOVE_NORMAL_PRIORITY_CLASS: "Above normal",
                 psutil.HIGH_PRIORITY_CLASS: "High", psutil.REALTIME_PRIORITY_CLASS: "Realtime"}


def ping_loop():
    while True:
        cmd = ["ping", "-n", "1", "-w", "1000", CFG["ping_target"]] if IS_WIN else ["ping", "-c", "1", "-W", "1", CFG["ping_target"]]
        ok, out = run(cmd, 4)
        m = re.search(r"time[=<]\s*([\d.,]+)\s*ms", out, re.I)
        PING.append(float(m.group(1).replace(",", ".")) if m else None)
        time.sleep(2)


# ============================================================ boost / restore
BOOST = {"active": False, "since": None, "game": None, "steps": [], "lowered": {}, "plan_before": None,
         "freed": 0, "auto": False}
LOCK = threading.Lock()


def save_state():
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"plan_before": BOOST["plan_before"], "lowered": BOOST["lowered"]}, f)


def free_memory(skip_pid=None):
    """Trim background apps + clear standby list. Returns bytes of RAM freed."""
    before = psutil.virtual_memory().available
    n = 0
    for p in psutil.process_iter(["name", "username"]):
        r = {"pid": p.pid, "name": p.info.get("name")}
        if (p.info.get("username") or "") != SELF_USER or r["pid"] in (skip_pid, os.getpid()) or is_never(r["name"]):
            continue
        if (r.get("name") or "").lower() in CFG["games"]:
            continue
        if trim_process(r["pid"]):
            n += 1
    purge_standby()
    time.sleep(0.6)
    return max(0, psutil.virtual_memory().available - before), n


def do_boost(auto=False):
    if not psutil:
        return
    with LOCK:
        if BOOST["active"]:
            restore(silent=True)
        if not PROCS:  # first look at the process list only primes the CPU counters
            sample()
            time.sleep(0.5)
        sample()
        g = LIVE["game"]
        steps = []
        BOOST.update(active=True, since=time.time(), game=g, steps=steps, lowered={}, auto=auto, freed=0)
        # 1. game priority
        if g:
            try:
                PROCS[g["pid"]].nice(psutil.HIGH_PRIORITY_CLASS)
                steps.append({"k": f"{g['name']} set to High priority", "ok": True,
                              "d": "Windows now gives your game first turn on the CPU"})
            except Exception:
                steps.append({"k": f"{g['name']} priority", "ok": None,
                              "d": "The game's anti-cheat protects it, so it can't be changed while running. "
                                   "Turn on \"Always start at High priority\" for it below instead"})
        else:
            steps.append({"k": "No game detected", "ok": None, "d": "Boosted the system anyway. Start your game and boost again to prioritise it"})
        # 2. background apps
        low = 0
        for r in LIVE["procs"]:
            if r["protected"] or (g and r["pid"] == g["pid"]) or r["name"].lower() in CFG["games"]:
                continue
            try:
                p = PROCS[r["pid"]]
                old = p.nice()
                if old == psutil.NORMAL_PRIORITY_CLASS:
                    p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                    BOOST["lowered"][str(r["pid"])] = {"name": r["name"], "old": old}
                    low += 1
            except Exception:
                pass
        steps.append({"k": f"{low} background apps moved to the back of the queue", "ok": True,
                      "d": "Browsers, launchers and updaters get CPU time only when your game doesn't need it"})
        # 3. memory
        freed, n = free_memory(g["pid"] if g else None)
        BOOST["freed"] = freed
        steps.append({"k": f"Freed {freed / 2**30:.1f} GB of RAM", "ok": True,
                      "d": f"Cleared cached memory and trimmed {n} background apps. Your game's memory was not touched"})
        # 4. power plan
        cur = active_plan()
        BOOST["plan_before"] = cur[0]
        g2, n2 = perf_plan()
        ok, _ = run(["powercfg", "/setactive", g2])
        steps.append({"k": f"Power plan: {n2}", "ok": ok,
                      "d": "Stops the CPU from napping between frames (less micro-stutter)" if ok else "Could not switch plan"})
        save_state()
        if IS_WIN:
            try:
                import winsound
                winsound.MessageBeep(0x40)
            except Exception:
                pass


def restore(silent=False):
    lowered = BOOST.get("lowered") or {}
    for pid, info in lowered.items():
        try:
            p = psutil.Process(int(pid))
            if p.name() == info["name"]:
                p.nice(info["old"])
        except Exception:
            pass
    g = BOOST.get("game")
    if g:
        try:
            p = psutil.Process(g["pid"])
            always_high = IS_WIN and reg_get(__import__("winreg").HKEY_LOCAL_MACHINE,
                                             IFEO + "\\" + g["exe"].lower() + r"\PerfOptions", "CpuPriorityClass") == 3
            if p.name() == g["exe"] and not always_high:
                p.nice(psutil.NORMAL_PRIORITY_CLASS)
        except Exception:
            pass
    if BOOST.get("plan_before"):
        run(["powercfg", "/setactive", BOOST["plan_before"]])
    BOOST.update(active=False, lowered={}, plan_before=None, game=None, steps=[] if not silent else BOOST["steps"])
    try:
        os.remove(STATE_FILE)
    except OSError:
        pass


def recover_after_crash():
    """If the app was closed mid-boost, put the power plan back."""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
        if st.get("plan_before"):
            run(["powercfg", "/setactive", st["plan_before"]])
        for pid in (st.get("lowered") or {}):
            try:
                pr = psutil.Process(int(pid))
                if IS_WIN and pr.nice() == psutil.BELOW_NORMAL_PRIORITY_CLASS:
                    pr.nice(psutil.NORMAL_PRIORITY_CLASS)
            except Exception:
                pass
        os.remove(STATE_FILE)
    except Exception:
        pass


# ============================================================ latency checklist
GBAR = r"Software\Microsoft\GameBar"
DVR1 = r"System\GameConfigStore"
DVR2 = r"Software\Microsoft\Windows\CurrentVersion\GameDVR"
MOUSE = r"Control Panel\Mouse"
GFX = r"SYSTEM\CurrentControlSet\Control\GraphicsDrivers"
IFEO = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options"


def checks():
    if not IS_WIN:
        return []
    import winreg as w
    HKCU, HKLM = w.HKEY_CURRENT_USER, w.HKEY_LOCAL_MACHINE
    out = []
    cur, best = LIVE["refresh"]
    if cur:
        ok = cur >= best
        out.append({"id": "hz", "name": "Monitor refresh rate", "ok": ok, "impact": "Huge",
                    "d": f"Running at {cur} Hz" + ("" if ok else f", but your monitor supports {best} Hz! At {cur} Hz every frame waits up to {1000 / cur:.0f} ms instead of {1000 / best:.0f} ms"),
                    "fix": None if ok else "open:display", "fixlabel": "Open display settings"})
    gm = reg_get(HKCU, GBAR, "AutoGameModeEnabled", 1)
    out.append({"id": "gamemode", "name": "Windows Game Mode", "ok": gm != 0, "impact": "Medium",
                "d": "On: Windows pauses updates and background work while you play" if gm != 0 else "Off: Windows may run updates and scans mid-game",
                "fix": None if gm != 0 else "gamemode", "fixlabel": "Turn on"})
    dvr = reg_get(HKCU, DVR1, "GameDVR_Enabled", 1) == 1 and reg_get(HKCU, DVR2, "AppCaptureEnabled", 1) == 1
    out.append({"id": "dvr", "name": "Xbox background recording", "ok": not dvr, "impact": "Medium",
                "d": "Off: no hidden video capture eating GPU time" if not dvr else
                "On: Windows is secretly recording gameplay, which costs GPU time and adds delay. (Turn it off unless you use Win+Alt+G clips)",
                "fix": "dvr" if dvr else None, "fixlabel": "Turn off"})
    ms = str(reg_get(HKCU, MOUSE, "MouseSpeed", "1"))
    out.append({"id": "mouse", "name": "Mouse acceleration", "ok": ms == "0", "impact": "Aim",
                "d": "Off: raw, consistent aim" if ms == "0" else "\"Enhance pointer precision\" is on, which changes how far your aim moves depending on hand speed",
                "fix": None if ms == "0" else "mouse", "fixlabel": "Turn off"})
    hags = reg_get(HKLM, GFX, "HwSchMode", 1)
    out.append({"id": "hags", "name": "Hardware-accelerated GPU scheduling", "ok": hags == 2, "impact": "Small",
                "d": "On: needed for DLSS Frame Generation; slightly lowers latency on most PCs" if hags == 2 else "Off: turn on in Graphics settings (needs a restart)",
                "fix": None if hags == 2 else "open:graphics", "fixlabel": "Open settings"})
    wifi = ethernet = False
    try:
        for n, s in psutil.net_if_stats().items():
            if not s.isup:
                continue
            if re.search(r"wi-?fi|wlan|wireless", n, re.I):
                wifi = True
            elif re.search(r"ethernet|lan|realtek|intel", n, re.I) and not re.search(r"vethernet|virtual|vmware|hyper-v|loopback|bluetooth", n, re.I):
                ethernet = True
    except Exception:
        pass
    out.append({"id": "net", "name": "Internet connection", "ok": ethernet or not wifi, "impact": "Big online",
                "d": "Wired (Ethernet): the lowest, steadiest ping" if ethernet else
                "Wi-Fi: causes ping spikes and packet loss. An Ethernet cable is the single best fix for online lag" if wifi else "Unknown"})
    plan = active_plan()[1] or ""
    perf = bool(re.search(r"high|ultimate|performance|höchst", plan, re.I))
    out.append({"id": "plan", "name": "Power plan", "ok": perf or BOOST["active"], "impact": "Small",
                "d": f"{plan or 'Unknown'}" + ("" if perf else " (Boost switches to Ultimate Performance while you play)")})
    return out


def ifeo_games():
    """Games that are set to always start at High priority (Windows applies it itself - anti-cheat safe)."""
    import winreg as w
    out = []
    seen = set()
    for exe, name in CFG["games"].items():
        if name in seen and not reg_get(w.HKEY_LOCAL_MACHINE, IFEO + "\\" + exe + r"\PerfOptions", "CpuPriorityClass"):
            continue
        seen.add(name)
        on = reg_get(w.HKEY_LOCAL_MACHINE, IFEO + "\\" + exe + r"\PerfOptions", "CpuPriorityClass") == 3
        out.append({"exe": exe, "name": name, "on": on})
    return out


def do_fix(fid):
    import winreg as w
    HKCU = w.HKEY_CURRENT_USER
    if fid == "gamemode":
        reg_set(HKCU, GBAR, "AutoGameModeEnabled", 1)
    elif fid == "dvr":
        reg_set(HKCU, DVR1, "GameDVR_Enabled", 0)
        reg_set(HKCU, DVR2, "AppCaptureEnabled", 0)
    elif fid == "mouse":
        reg_set(HKCU, MOUSE, "MouseSpeed", "0")
        reg_set(HKCU, MOUSE, "MouseThreshold1", "0")
        reg_set(HKCU, MOUSE, "MouseThreshold2", "0")
        arr = (ctypes.c_int * 3)(0, 0, 0)
        u32.SystemParametersInfoW(0x0004, 0, arr, 0x01 | 0x02)  # SPI_SETMOUSE, apply now
    elif fid.startswith("open:"):
        t = {"display": "ms-settings:display-advanced", "graphics": "ms-settings:display-advancedgraphics",
             "gamemode": "ms-settings:gaming-gamemode"}.get(fid[5:])
        if t:
            subprocess.Popen(["cmd", "/c", "start", t], creationflags=NOWIN)


def set_ifeo(exe, on):
    import winreg as w
    key = IFEO + "\\" + exe + r"\PerfOptions"
    if on:
        reg_set(w.HKEY_LOCAL_MACHINE, key, "CpuPriorityClass", 3)
    else:
        reg_del_tree(w.HKEY_LOCAL_MACHINE, key)


# ============================================================ background loop
def loop():
    try:
        if IS_WIN:
            enable_privilege("SeDebugPrivilege")
    except Exception as e:
        log("privilege", repr(e))
    try:
        LIVE["refresh"] = refresh_rates()
    except Exception as e:
        log("refresh rate", repr(e))
    last_refresh = time.time()
    last_purge = 0
    while True:
        try:
            sample()
            g = LIVE["game"]
            # auto boost when a known game starts, restore when it closes
            if CFG.get("auto_boost"):
                if g and g.get("known") and not BOOST["active"]:
                    time.sleep(8)  # let the game finish loading first
                    do_boost(auto=True)
                elif BOOST["active"] and BOOST["auto"] and not g:
                    restore()
            if BOOST["active"] and BOOST.get("game") and not g and not BOOST["auto"]:
                restore()
            # keep RAM free while gaming (like ISLC): only when free memory gets low, at most once a minute
            if (CFG.get("auto_standby_clean") and BOOST["active"] and time.time() - last_purge > 60
                    and LIVE["mem"].get("free_pct", 100) < CFG.get("standby_clean_below_free_pct", 15)):
                last_purge = time.time()
                if purge_standby():
                    BOOST["steps"].append({"k": "Auto-cleared cached memory", "ok": True,
                                           "d": time.strftime("%H:%M:%S") + ": free RAM had dropped low"})
            if time.time() - last_refresh > 30:
                LIVE["refresh"] = refresh_rates()
                last_refresh = time.time()
        except Exception as e:
            import traceback
            log("loop", traceback.format_exc())
        time.sleep(2)


def hotkey_loop():
    """Ctrl+Alt+B toggles boost from inside a game."""
    if not IS_WIN:
        return
    if not u32.RegisterHotKey(None, 1, 0x0002 | 0x0001 | 0x4000, 0x42):
        log("hotkey busy")
        return
    msg = wintypes.MSG()
    while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == 0x0312:
            threading.Thread(target=(restore if BOOST["active"] else do_boost), daemon=True).start()


# ============================================================ web server
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype="application/json", code=200):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):
        return (self.headers.get("Host") or "").split(":")[0] in ("localhost", "127.0.0.1")

    def do_GET(self):
        if not self.host_ok():
            return self.send({"error": "forbidden"}, code=403)
        p = urllib.parse.urlparse(self.path).path
        if p in ("/", "/index.html"):
            with open(os.path.join(HERE, "boost.html"), encoding="utf-8") as f:
                return self.send(f.read().replace("__GB_TOKEN__", TOKEN).encode(), "text/html; charset=utf-8")
        if p == "/api/state":
            return self.send({"ts": time.time(), "live": LIVE, "boost": BOOST, "hist": list(HIST),
                              "checks": checks(), "ifeo": ifeo_games() if IS_WIN else [],
                              "settings": {k: CFG.get(k) for k in ("auto_boost", "auto_standby_clean",
                                                                   "standby_clean_below_free_pct", "hotkey")},
                              "plan": active_plan()[1] if IS_WIN else None})
        self.send({"error": "not found"}, code=404)

    def do_POST(self):
        if not self.host_ok() or self.headers.get("X-Token") != TOKEN:
            return self.send({"error": "forbidden"}, code=403)
        p = urllib.parse.urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        try:
            b = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            b = {}
        go = lambda f, *a: threading.Thread(target=f, args=a, daemon=True).start()
        if p == "/api/boost":
            go(do_boost)
        elif p == "/api/restore":
            go(restore)
        elif p == "/api/freeram":
            def fr():
                freed, n = free_memory(LIVE["game"]["pid"] if LIVE["game"] else None)
                BOOST["last_free"] = {"ts": time.time(), "freed": freed, "apps": n}
            go(fr)
        elif p == "/api/proc":
            pid, act = int(b.get("pid", 0)), b.get("action")
            row = next((r for r in LIVE["procs"] if r["pid"] == pid), None)
            if not row or row["protected"]:
                return self.send({"error": "That app is protected (Windows, anti-cheat, audio or input software)."}, code=403)
            try:
                pr = psutil.Process(pid)
                if act == "trim":
                    trim_process(pid)
                elif act == "lower":
                    pr.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
                elif act == "normal":
                    pr.nice(psutil.NORMAL_PRIORITY_CLASS)
                elif act == "close":
                    pr.terminate()
            except Exception as e:
                return self.send({"error": str(e)}, code=500)
        elif p == "/api/addgame":
            pid = int(b.get("pid", 0))
            row = next((r for r in LIVE["procs"] if r["pid"] == pid), None)
            if not row or is_never(row["name"]) or not re.match(r"^[\w .()+-]+\.exe$", row["name"], re.I):
                return self.send({"error": "That app can't be a game."}, code=400)
            add_game(row["name"].lower(), re.sub(r"\.exe$", "", row["name"], flags=re.I))
        elif p == "/api/fix":
            do_fix(str(b.get("id")))
        elif p == "/api/ifeo":
            exe = str(b.get("exe", "")).lower()
            if not game_name(exe):
                return self.send({"error": "unknown game"}, code=400)
            set_ifeo(exe, bool(b.get("on")))
        elif p == "/api/settings":
            kw = {k: b[k] for k in ("auto_boost", "auto_standby_clean") if k in b}
            save_cfg_keys(**kw)
        else:
            return self.send({"error": "not found"}, code=404)
        self.send({"ok": True})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=CFG["port"])
    ap.add_argument("--restore-only", action="store_true", help="undo a boost left behind (used by the uninstaller) and exit")
    a = ap.parse_args()
    log("Game Boost starting, admin:", bool(IS_WIN and ctypes.windll.shell32.IsUserAnAdmin()))
    recover_after_crash()
    if a.restore_only:
        return
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=ping_loop, daemon=True).start()
    threading.Thread(target=hotkey_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    if sys.stdout:
        print(f"Game Boost running -> http://localhost:{a.port}")
    try:
        srv.serve_forever()
    finally:
        if BOOST["active"]:
            restore()


if __name__ == "__main__":
    main()
