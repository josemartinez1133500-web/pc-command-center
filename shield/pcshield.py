#!/usr/bin/env python3
"""
PC Shield - security, antivirus and cleanup dashboard for Windows 10/11.

Antivirus scanning uses Microsoft Defender (built into Windows), driven through its official
PowerShell commands. Cleanup only ever touches the junk folders listed in CATEGORIES below.

    pythonw pcshield.py            # normally started (elevated) by the "PC Shield" icon
    python  pcshield.py --port 8780
"""
import argparse, ctypes, glob, json, os, platform, re, secrets, subprocess, sys, threading, time
import urllib.parse
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

try:
    import psutil
except ImportError:
    psutil = None

HERE = os.path.dirname(os.path.abspath(__file__))
IS_WIN = platform.system() == "Windows"
NOWIN = 0x08000000 if IS_WIN else 0
TOKEN = os.environ.get("PCHUB_TOKEN") or secrets.token_hex(16)  # every state-changing request must carry this (blocks other websites)
HIST_FILE = os.path.join(HERE, "history.json")
LOCK = threading.Lock()


def log(*a):
    if sys.stderr:
        print(*a, file=sys.stderr)


def ps(script, timeout=60, sta=False):
    """Run a PowerShell snippet and return (ok, stdout)."""
    args = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
    if sta:
        args.append("-STA")
    args += ["-Command", script]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, creationflags=NOWIN,
                           encoding="utf-8", errors="replace")
        return r.returncode == 0, (r.stdout or "").strip() or (r.stderr or "").strip()
    except Exception as e:
        return False, str(e)


def ps_json(script, timeout=60):
    ok, out = ps(script, timeout)
    if not ok or not out:
        return None
    try:
        return json.loads(out)
    except Exception:
        log("bad json from powershell:", out[:300])
        return None


def as_list(x):
    return [] if x is None else x if isinstance(x, list) else [x]


def q(s):  # PowerShell single-quote escaping
    return "'" + str(s).replace("'", "''") + "'"


# ======================================================================== history
def load_hist():
    try:
        with open(HIST_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"cleanups": [], "scans": []}


def save_hist(h):
    h["cleanups"] = h["cleanups"][-200:]
    h["scans"] = h["scans"][-200:]
    with open(HIST_FILE, "w", encoding="utf-8") as f:
        json.dump(h, f)


HIST = load_hist()

# ======================================================================== security checks
SEC_PS = r"""
$ErrorActionPreference='SilentlyContinue'
function U($d){ if($d -and $d.Year -gt 1601){ ([DateTimeOffset]$d).ToUnixTimeSeconds() } else { $null } }
$o=[ordered]@{}
$mp=Get-MpComputerStatus
if($mp){ $o.defender=[ordered]@{ service=$mp.AMServiceEnabled; av=$mp.AntivirusEnabled; realtime=$mp.RealTimeProtectionEnabled;
  tamper=$mp.IsTamperProtected; behavior=$mp.BehaviorMonitorEnabled; defs_ts=(U $mp.AntivirusSignatureLastUpdated);
  defs_ver=$mp.AntivirusSignatureVersion; quick_ts=(U $mp.QuickScanEndTime); full_ts=(U $mp.FullScanEndTime);
  engine=$mp.AMEngineVersion; mode=[string]$mp.AMRunningMode } }
$pf=Get-MpPreference
if($pf){ $o.pua=[int]$pf.PUAProtection; $o.cfa=[int]$pf.EnableControlledFolderAccess }
$o.av_products=@(Get-CimInstance -Namespace root/SecurityCenter2 -ClassName AntiVirusProduct | ForEach-Object {
  [ordered]@{ name=$_.displayName; on=((($_.productState -shr 12) -band 0xF) -eq 1); uptodate=((($_.productState -shr 4) -band 0xF) -eq 0) } })
$o.firewall=@(Get-NetFirewallProfile | ForEach-Object { [ordered]@{ name=$_.Name; on=[bool]$_.Enabled } })
$o.uac=(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System').EnableLUA
try { $o.secureboot=[bool](Confirm-SecureBootUEFI) } catch { $o.secureboot=$null }
try { $t=Get-Tpm; $o.tpm=[bool]$t.TpmReady } catch { $o.tpm=$null }
try { $b=Get-BitLockerVolume -MountPoint $env:SystemDrive; $o.bitlocker=[string]$b.ProtectionStatus } catch { $o.bitlocker=$null }
$hf=Get-HotFix | Where-Object InstalledOn | Sort-Object InstalledOn -Descending | Select-Object -First 1
$o.last_update=(U $hf.InstalledOn); $o.last_update_kb=$hf.HotFixID
$o.reboot=(Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired')
$o.rdp_off=((Get-ItemProperty 'HKLM:\System\CurrentControlSet\Control\Terminal Server').fDenyTSConnections -eq 1)
$ss=(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer').SmartScreenEnabled
$o.smartscreen=if($ss){[string]$ss}else{'On'}
$os=Get-CimInstance Win32_OperatingSystem
$o.os=$os.Caption + ' ' + $os.Version
$o.last_boot=(U $os.LastBootUpTime)
$o | ConvertTo-Json -Depth 5 -Compress
"""

THREAT_PS = r"""
$ErrorActionPreference='SilentlyContinue'
function U($d){ if($d -and $d.Year -gt 1601){ ([DateTimeOffset]$d).ToUnixTimeSeconds() } else { $null } }
$names=@{}; $sev=@{}
Get-MpThreat | ForEach-Object { $names[[string]$_.ThreatID]=$_.ThreatName; $sev[[string]$_.ThreatID]=$_.SeverityID }
@(Get-MpThreatDetection | Sort-Object InitialDetectionTime -Descending | Select-Object -First 60 | ForEach-Object {
  [ordered]@{ id=[string]$_.ThreatID; name=$names[[string]$_.ThreatID]; severity=$sev[[string]$_.ThreatID];
    ts=(U $_.InitialDetectionTime); status=$_.ThreatStatusID; ok=$_.ActionSuccess; files=@($_.Resources | Select-Object -First 3) } }) | ConvertTo-Json -Depth 4 -Compress
"""
THREAT_STATUS = {0: "Unknown", 1: "Detected", 2: "Cleaned", 3: "Quarantined", 4: "Removed", 5: "Allowed",
                 6: "Blocked", 102: "Quarantine failed", 103: "Remove failed", 104: "Allow failed", 105: "Abandoned",
                 107: "Block failed"}
SEVERITY = {0: "Unknown", 1: "Low", 2: "Moderate", 4: "High", 5: "Severe"}


def score_security(s):
    """Return checklist items and a 0-100 score."""
    now = time.time()
    d = s.get("defender") or {}
    prods = s.get("av_products") or []
    third = [p for p in prods if p.get("on") and "defender" not in (p.get("name") or "").lower()]
    items = []

    def add(id, name, ok, pts, detail, fix=None, fixlabel=None, info=False):
        items.append({"id": id, "name": name, "ok": ok, "pts": pts, "detail": detail, "fix": fix, "fixlabel": fixlabel,
                      "info": info})

    av_on = bool(d.get("realtime") and d.get("av")) or bool(third)
    add("av", "Antivirus protection", av_on, 25,
        ("Microsoft Defender real-time protection is on" if d.get("realtime") else
         f"Protected by {third[0]['name']}" if third else "Real-time protection is OFF - your PC is exposed"),
        None if av_on else "open:security", None if av_on else "Turn on")
    if third:
        defs_ok = all(p.get("uptodate") for p in third)
        add("defs", "Virus definitions", defs_ok, 10, f"{third[0]['name']} reports definitions are "
            + ("up to date" if defs_ok else "out of date"), None if defs_ok else "open:security", "Open")
    else:
        age = (now - d["defs_ts"]) / 86400 if d.get("defs_ts") else None
        ok = age is not None and age < 3
        add("defs", "Virus definitions", ok, 10,
            "Unknown" if age is None else f"Updated {age:.0f} day{'s' if round(age) != 1 else ''} ago" +
            (f" (v{d.get('defs_ver')})" if d.get("defs_ver") else ""), None if ok else "defs", "Update now")
    last = max([x for x in (d.get("quick_ts"), d.get("full_ts")) if x] or [0])
    sage = (now - last) / 86400 if last else None
    ok = sage is not None and sage < 7
    add("scan", "Recent virus scan", ok or bool(third), 10,
        "Never scanned" if sage is None else f"Last scan {sage:.0f} day{'s' if round(sage) != 1 else ''} ago",
        None if ok else "scan:quick", "Quick scan")
    fw = s.get("firewall") or []
    off = [f["name"] for f in fw if not f.get("on")]
    add("fw", "Firewall", bool(fw) and not off, 15,
        "On for Domain, Private and Public networks" if fw and not off else
        ("Off for: " + ", ".join(off)) if off else "Unknown", "firewall" if off else None, "Turn on")
    add("uac", "User Account Control", s.get("uac") == 1, 10,
        "Apps must ask before making changes" if s.get("uac") == 1 else "Disabled - apps can change your PC silently",
        None if s.get("uac") == 1 else "open:uac", "Open")
    lu = s.get("last_update")
    uage = (now - lu) / 86400 if lu else None
    ok = uage is not None and uage < 35
    add("wu", "Windows Update", ok, 10,
        "Unknown" if uage is None else f"Last update installed {uage:.0f} days ago ({s.get('last_update_kb')})" +
        (" - restart needed to finish" if s.get("reboot") else ""), None if ok and not s.get("reboot") else "open:update",
        "Check for updates")
    add("pua", "Block unwanted apps (PUA)", s.get("pua") == 1 or bool(third), 5,
        "Blocks adware, bundled toolbars and crypto-miners" if s.get("pua") == 1 else
        "Off - adware bundled with free downloads can get through", None if s.get("pua") == 1 or third else "pua",
        "Turn on")
    add("tamper", "Tamper protection", bool(d.get("tamper")) or bool(third), 5,
        "Malware can't switch Defender off" if d.get("tamper") else "Off - malware could disable Defender",
        None if d.get("tamper") or third else "open:security", "Open")
    add("sb", "Secure Boot", s.get("secureboot") is True, 5,
        "Blocks boot-level malware (rootkits)" if s.get("secureboot") else
        "Off or not supported - turn on in BIOS (needed for some anti-cheat, e.g. Valorant / Battlefield 6)")
    add("tpm", "TPM security chip", s.get("tpm") is True, 5,
        "Ready" if s.get("tpm") else "Not ready - enable fTPM / PTT in BIOS")
    bl = s.get("bitlocker")
    add("bl", "Drive encryption (BitLocker)", bl == "On", 0,
        "System drive is encrypted" if bl == "On" else "Not encrypted (optional - mainly matters for laptops)", info=True)
    add("rdp", "Remote Desktop", s.get("rdp_off") is not False, 0,
        "Off (good unless you use it)" if s.get("rdp_off") is not False else "On - turn off if you don't use it",
        None if s.get("rdp_off") is not False else "open:rdp", "Open", info=True)
    total = sum(i["pts"] for i in items)
    got = sum(i["pts"] for i in items if i["ok"])
    return items, round(100 * got / total) if total else 0


# ======================================================================== cleanup categories
L, R, P, W, U = "%LOCALAPPDATA%", "%APPDATA%", "%PROGRAMDATA%", "%WINDIR%", "%USERPROFILE%"
CHROMIUM = {"Google Chrome": L + r"\Google\Chrome\User Data", "Microsoft Edge": L + r"\Microsoft\Edge\User Data",
            "Brave": L + r"\BraveSoftware\Brave-Browser\User Data", "Opera GX": L + r"\Opera Software\Opera GX Stable",
            "Opera": L + r"\Opera Software\Opera Stable"}
CATEGORIES = [
    # id, name, group, description, path patterns, min age (hours), modes, warning
    ("user_temp", "Your temp files", "Windows", "Leftovers from installers and apps", [r"%TEMP%"], 24, "qfc", None),
    ("win_temp", "Windows temp files", "Windows", "System-wide temporary files", [W + r"\Temp"], 24, "qfc", None),
    ("recycle", "Recycle Bin", "Windows", "Files you already deleted", ["::recycle"], 0, "qfc",
     "Empties the Recycle Bin for good"),
    ("dumps", "Crash dumps", "Windows", "Memory dumps from crashed apps and blue screens",
     [L + r"\CrashDumps", W + r"\Minidump", W + r"\MEMORY.DMP", W + r"\LiveKernelReports\*.dmp"], 0, "qfc", None),
    ("wer", "Error reports", "Windows", "Windows Error Reporting files",
     [P + r"\Microsoft\Windows\WER\ReportArchive", P + r"\Microsoft\Windows\WER\ReportQueue",
      L + r"\Microsoft\Windows\WER"], 0, "qfc", None),
    ("thumbs", "Old log files", "Windows", "Setup and CBS logs older than 2 weeks",
     [W + r"\Logs\CBS\*.log", W + r"\Logs\DISM\*.log", W + r"\Panther\*.log"], 24 * 14, "fc", None),
    ("wu", "Windows Update downloads", "Windows", "Update files that are already installed",
     [W + r"\SoftwareDistribution\Download"], 24 * 7, "fc", None),
    ("do", "Delivery Optimization cache", "Windows", "Update pieces shared with other PCs",
     [W + r"\ServiceProfiles\NetworkService\AppData\Local\Microsoft\Windows\DeliveryOptimization\Cache"], 0, "fc", None),
    ("chromium", "Browser cache", "Browsers", "Cached web pages and images (Chrome, Edge, Brave, Opera). "
     "Logins, history and passwords are NOT touched", ["::chromium"], 0, "qfc", "Close your browsers for the best result"),
    ("firefox", "Firefox cache", "Browsers", "Cached web pages (logins and history are kept)",
     [L + r"\Mozilla\Firefox\Profiles\*\cache2"], 0, "qfc", None),
    ("discord", "Discord cache", "Apps", "Cached images and videos",
     [R + r"\discord\Cache", R + r"\discord\Code Cache", R + r"\discord\GPUCache"], 0, "qfc", None),
    ("steam", "Steam web cache", "Apps", "Store and overlay browser cache",
     [L + r"\Steam\htmlcache", L + r"\Steam\appcache\httpcache"], 0, "qfc", None),
    ("spotify", "Spotify cache", "Apps", "Streamed song cache",
     [L + r"\Spotify\Data", L + r"\Packages\SpotifyAB.SpotifyMusic_*\LocalCache\Spotify\Data"], 0, "fc", None),
    ("teams", "Teams / Office cache", "Apps", "Cached chat media",
     [R + r"\Microsoft\Teams\Cache", L + r"\Microsoft\Office\16.0\OfficeFileCache"], 0, "fc", None),
    ("shader", "GPU shader cache", "Gaming", "NVIDIA / AMD / DirectX shader caches",
     [L + r"\NVIDIA\DXCache", L + r"\NVIDIA\GLCache", L + r"\AMD\DxCache", L + r"\AMD\DxcCache", L + r"\D3DSCache"],
     0, "c", "Games rebuild these - the first launch after cleaning may stutter briefly"),
]
MODE_KEY = {"quick": "q", "full": "f", "custom": "c"}


def expand(p):
    return re.sub(r"%([^%]+)%", lambda m: os.environ.get(m.group(1).upper(), os.environ.get(m.group(1), m.group(0))), p)


def roots_for(cat_id, patterns):
    out = []
    for p in patterns:
        if p == "::chromium":
            for name, base in CHROMIUM.items():
                b = expand(base)
                for prof in [b] + glob.glob(os.path.join(b, "*")):
                    for sub in ("Cache", "Code Cache", "GPUCache", os.path.join("Service Worker", "CacheStorage")):
                        d = os.path.join(prof, sub)
                        if os.path.isdir(d):
                            out.append(d)
            continue
        if p.startswith("::"):
            continue
        e = expand(p)
        if "%" in e:
            continue
        out.extend(glob.glob(e) if any(c in e for c in "*?") else [e])
    return [r for r in dict.fromkeys(out) if os.path.exists(r)]


def _reparse(st):
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def walk_files(root, min_age_h, dirs_out=None):
    """Yield (path, size) for files under root (or root itself if a file). Never follows links/junctions."""
    cut = time.time() - min_age_h * 3600
    try:
        st = os.stat(root, follow_symlinks=False)
    except OSError:
        return
    if os.path.islink(root) or _reparse(st):
        return
    if not os.path.isdir(root):
        if st.st_mtime <= cut:
            yield root, st.st_size
        return
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            it = list(os.scandir(d))
        except OSError:
            continue
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
                if e.is_symlink() or _reparse(st):
                    continue
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                    if dirs_out is not None:
                        dirs_out.append(e.path)
                elif st.st_mtime <= cut:
                    yield e.path, st.st_size
            except OSError:
                continue


def recycle_info():
    if not IS_WIN:
        return 0, 0

    class SHQ(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint32), ("i64Size", ctypes.c_int64), ("i64NumItems", ctypes.c_int64)]

    info = SHQ()
    info.cbSize = ctypes.sizeof(SHQ)
    if ctypes.windll.shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) == 0:
        return info.i64Size, info.i64NumItems
    return 0, 0


def empty_recycle():
    if IS_WIN:
        ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, 0x1 | 0x2 | 0x4)


CLEAN = {"phase": "idle", "mode": None, "cats": [], "progress": 0, "current": "", "freed": 0, "deleted": 0,
         "skipped": 0, "started": None, "finished": None}


def analyze(mode, only=None):
    with LOCK:
        if CLEAN["phase"] in ("analyzing", "cleaning"):
            return
        CLEAN.update(phase="analyzing", mode=mode, cats=[], progress=0, freed=0, deleted=0, skipped=0,
                     started=time.time(), finished=None)
    key = MODE_KEY.get(mode, "c")
    cats = []
    for i, (cid, name, group, desc, pats, age, modes, warn) in enumerate(CATEGORIES):
        CLEAN["current"] = name
        CLEAN["progress"] = i / len(CATEGORIES)
        size = files = 0
        if pats == ["::recycle"]:
            size, files = recycle_info()
        else:
            for r in roots_for(cid, pats):
                for _, sz in walk_files(r, age):
                    size += sz
                    files += 1
        default = (key in modes) if mode != "custom" else (cid in (only or []) if only is not None else "q" in modes)
        cats.append({"id": cid, "name": name, "group": group, "desc": desc, "size": size, "files": files,
                     "checked": bool(default and files), "warn": warn, "in_mode": key in modes})
        CLEAN["cats"] = cats[:]
    CLEAN.update(phase="ready", progress=1, current="", cats=cats)


def clean(ids):
    with LOCK:
        if CLEAN["phase"] in ("analyzing", "cleaning"):
            return
        CLEAN.update(phase="cleaning", progress=0, freed=0, deleted=0, skipped=0, started=time.time())
    chosen = [c for c in CATEGORIES if c[0] in ids]
    for i, (cid, name, group, desc, pats, age, modes, warn) in enumerate(chosen):
        CLEAN["current"] = name
        CLEAN["progress"] = i / max(1, len(chosen))
        if pats == ["::recycle"]:
            sz, n = recycle_info()
            empty_recycle()
            s2, n2 = recycle_info()
            CLEAN["freed"] += max(0, sz - s2)
            CLEAN["deleted"] += max(0, n - n2)
            continue
        for r in roots_for(cid, pats):
            dirs = []
            for path, sz in walk_files(r, age, dirs):
                try:
                    os.remove(path)
                    CLEAN["freed"] += sz
                    CLEAN["deleted"] += 1
                except OSError:
                    CLEAN["skipped"] += 1  # in use / no permission - leave it
            for d in sorted(dirs, key=len, reverse=True):  # tidy now-empty folders, never the root itself
                try:
                    os.rmdir(d)
                except OSError:
                    pass
    for c in CLEAN["cats"]:
        if c["id"] in ids:
            c["checked"] = False
    CLEAN.update(phase="done", progress=1, current="", finished=time.time())
    HIST["cleanups"].append({"ts": time.time(), "freed": CLEAN["freed"], "files": CLEAN["deleted"],
                             "mode": CLEAN["mode"], "skipped": CLEAN["skipped"]})
    save_hist(HIST)


# ======================================================================== large files
LARGE = {"running": False, "files": [], "scanned": 0, "old_downloads": None, "ts": None}
SKIP_DIRS = {"appdata", "$recycle.bin", "system volume information", "node_modules", ".git"}


def find_large(min_mb=500):
    if LARGE["running"]:
        return
    LARGE.update(running=True, files=[], scanned=0)
    home = os.path.expanduser("~")
    found = []
    stack = [home]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
                if e.is_symlink() or _reparse(st):
                    continue
                if e.is_dir(follow_symlinks=False):
                    if e.name.lower() not in SKIP_DIRS and not e.name.startswith("."):
                        stack.append(e.path)
                else:
                    LARGE["scanned"] += 1
                    if st.st_size >= min_mb * 2**20:
                        found.append({"path": e.path, "size": st.st_size, "mtime": st.st_mtime,
                                      "atime": getattr(st, "st_atime", None)})
            except OSError:
                continue
    found.sort(key=lambda x: -x["size"])
    dl = os.path.join(home, "Downloads")
    old = [0, 0]
    for _, sz in walk_files(dl, 24 * 90):
        old[0] += sz
        old[1] += 1
    LARGE.update(running=False, files=found[:40], old_downloads={"size": old[0], "files": old[1], "path": dl},
                 ts=time.time())


def recycle_file(path):
    """Send one file to the Recycle Bin (recoverable)."""
    ok, out = ps("Add-Type -AssemblyName Microsoft.VisualBasic; [Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile("
                 + q(path) + ", 'OnlyErrorDialogs', 'SendToRecycleBin')", 60)
    return ok


# ======================================================================== startup apps
SA = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"


def startup_sources():
    if not IS_WIN:
        return []
    import winreg as w
    run = r"Software\Microsoft\Windows\CurrentVersion\Run"
    return [("reg", w.HKEY_CURRENT_USER, run, w.HKEY_CURRENT_USER, SA + r"\Run", "You"),
            ("reg", w.HKEY_LOCAL_MACHINE, run, w.HKEY_LOCAL_MACHINE, SA + r"\Run", "All users"),
            ("reg", w.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run",
             w.HKEY_LOCAL_MACHINE, SA + r"\Run32", "All users"),
            ("dir", expand(R + r"\Microsoft\Windows\Start Menu\Programs\Startup"), None, w.HKEY_CURRENT_USER,
             SA + r"\StartupFolder", "You"),
            ("dir", expand(P + r"\Microsoft\Windows\Start Menu\Programs\StartUp"), None, w.HKEY_LOCAL_MACHINE,
             SA + r"\StartupFolder", "All users")]


def _approved(w, hive, key, name):
    try:
        with w.OpenKey(hive, key, 0, w.KEY_READ | w.KEY_WOW64_64KEY) as k:
            v, _ = w.QueryValueEx(k, name)
            return not (bytes(v)[0] & 1)
    except OSError:
        return True


def list_startup():
    if not IS_WIN:
        return []
    import winreg as w
    out = []
    for kind, a, b, ahive, akey, who in startup_sources():
        names = []
        if kind == "reg":
            try:
                with w.OpenKey(a, b, 0, w.KEY_READ | w.KEY_WOW64_64KEY) as k:
                    i = 0
                    while True:
                        try:
                            n, v, _ = w.EnumValue(k, i)
                        except OSError:
                            break
                        names.append((n, str(v)))
                        i += 1
            except OSError:
                pass
        elif os.path.isdir(a):
            names = [(f, os.path.join(a, f)) for f in os.listdir(a) if f.lower() != "desktop.ini"]
        for n, cmd in names:
            exe = re.search(r'"?([A-Za-z]:\\[^"]+?\.(exe|lnk|bat|cmd|vbs))', cmd, re.I)
            out.append({"id": f"{len(out)}", "name": re.sub(r"\.lnk$", "", n, flags=re.I), "raw": n, "cmd": cmd,
                        "who": who, "enabled": _approved(w, ahive, akey, n), "akey": akey,
                        "ahive": "HKCU" if ahive == w.HKEY_CURRENT_USER else "HKLM",
                        "file": exe.group(1) if exe else None})
    return out


STARTUP = {"items": [], "ts": 0}


def set_startup(item, enabled):
    import winreg as w
    hive = w.HKEY_CURRENT_USER if item["ahive"] == "HKCU" else w.HKEY_LOCAL_MACHINE
    if enabled:
        data = bytes([2] + [0] * 11)
    else:
        ft = int((time.time() + 11644473600) * 1e7)
        data = bytes([3, 0, 0, 0]) + ft.to_bytes(8, "little")
    with w.CreateKeyEx(hive, item["akey"], 0, w.KEY_SET_VALUE | w.KEY_WOW64_64KEY) as k:
        w.SetValueEx(k, item["raw"], 0, w.REG_BINARY, data)


# ======================================================================== antivirus scans
SCAN = {"running": False, "kind": None, "path": None, "started": None, "finished": None, "result": None,
        "error": None, "updating": False, "update_msg": None, "removing": False}
SEC = {"raw": {}, "items": [], "score": None, "ts": 0, "threats": [], "loading": False}


def refresh_security():
    if SEC["loading"]:
        return
    SEC["loading"] = True
    try:
        raw = ps_json(SEC_PS, 90) or {}
        items, score = score_security(raw)
        th = as_list(ps_json(THREAT_PS, 60))
        hidden = set(HIST.get("hidden_threats") or [])
        for t in th:
            t["status_txt"] = THREAT_STATUS.get(t.get("status"), "Unknown")
            t["severity_txt"] = SEVERITY.get(t.get("severity"), "Unknown")
            t["files"] = [re.sub(r"^\w+:_?", "", f) for f in as_list(t.get("files"))]
            classify_threat(t)
            t["hidden"] = t["key"] in hidden and not t["active"]
        SEC.update(raw=raw, items=items, score=score, threats=th, ts=time.time(),
                   active_threats=sum(1 for t in th if t["active"]))
    finally:
        SEC["loading"] = False


ACTIVE_STATUS = {1, 102, 103, 105, 107}  # detected / quarantine, remove or block failed / abandoned
RESOLVED_STATUS = {2, 3, 4, 6}          # cleaned / quarantined / removed / blocked


def classify_threat(t):
    """Decide whether a Defender detection still matters. Defender keeps its history forever, even once a threat
    is quarantined, so the history alone says nothing about whether the PC is still affected."""
    st = t.get("status")
    paths = [f for f in t.get("files") or [] if re.match(r"^[A-Za-z]:\\", f)]
    still_there = [f for f in paths if os.path.exists(f)]
    t["key"] = f'{t.get("id")}:{t.get("ts")}'
    t["file_check"] = ("still on this PC" if still_there else "file is gone") if paths else None
    if st in RESOLVED_STATUS:
        t["active"] = False
        t["resolved_txt"] = t["status_txt"]
    elif paths and not still_there:
        # e.g. status Unknown or Detected, but the flagged file no longer exists: nothing left to remove
        t["active"] = False
        t["status_txt"] = "Gone"
        t["resolved_txt"] = "Gone (file deleted)"
    elif st in ACTIVE_STATUS or (st == 0 and still_there):
        t["active"] = True
    else:
        t["active"] = False
        t["resolved_txt"] = "No longer active"
    name = (t.get("name") or "").lower()
    if name.startswith("vulnerabledriver"):
        t["note"] = ("Not a virus: an old hardware-access driver (WinRing0) that fan, RGB and temperature tools "
                     "(older LibreHardwareMonitor, FanControl, MSI/Razer/Corsair software…) install. Windows "
                     "blocks it because malware could misuse it. Update or remove the tool that installed it.")
    elif name.startswith(("pua:", "pup")):
        t["note"] = "Potentially unwanted app: usually adware bundled with a free download, not a virus."


def hide_resolved():
    keys = set(HIST.get("hidden_threats") or [])
    keys |= {t["key"] for t in SEC.get("threats") or [] if not t.get("active")}
    HIST["hidden_threats"] = sorted(keys)[-500:]
    save_hist(HIST)
    for t in SEC.get("threats") or []:
        t["hidden"] = t["key"] in keys and not t["active"]


def show_hidden():
    HIST["hidden_threats"] = []
    save_hist(HIST)
    for t in SEC.get("threats") or []:
        t["hidden"] = False


def defender_usable():
    d = (SEC["raw"] or {}).get("defender") or {}
    return bool(d.get("service")) and "passive" not in (d.get("mode") or "").lower()


def run_scan(kind, path=None):
    if SCAN["running"]:
        return
    SCAN.update(running=True, kind=kind, path=path, started=time.time(), finished=None, result=None, error=None)
    cmd = {"quick": "Start-MpScan -ScanType QuickScan", "full": "Start-MpScan -ScanType FullScan",
           "custom": f"Start-MpScan -ScanType CustomScan -ScanPath {q(path)}"}[kind]
    ok, out = ps(cmd, timeout=6 * 3600)
    SCAN["finished"] = time.time()
    if SCAN.get("cancelled"):
        SCAN["error"] = "Scan cancelled"
        SCAN["cancelled"] = False
    elif not ok:
        SCAN["error"] = (out or "Scan failed")[:300]
    refresh_security()
    new = [t for t in SEC["threats"] if (t.get("ts") or 0) >= SCAN["started"] - 5]
    SCAN["result"] = {"threats": new, "duration": SCAN["finished"] - SCAN["started"]}
    HIST["scans"].append({"ts": SCAN["started"], "kind": kind, "path": path, "duration": SCAN["finished"] - SCAN["started"],
                          "threats": len(new), "error": SCAN["error"]})
    save_hist(HIST)
    SCAN["running"] = False


def cancel_scan():
    SCAN["cancelled"] = True
    mp = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Windows Defender", "MpCmdRun.exe")
    try:
        subprocess.run([mp, "-Cancel"], capture_output=True, timeout=30, creationflags=NOWIN)
    except Exception as e:
        log("cancel failed", e)


def update_defs():
    if SCAN["updating"]:
        return
    SCAN.update(updating=True, update_msg="Downloading the latest virus definitions…")
    ok, out = ps("Update-MpSignature", 600)
    SCAN.update(updating=False, update_msg="Definitions updated" if ok else "Update failed: " + out[:200])
    refresh_security()


def remove_threats():
    SCAN["removing"] = True
    ps("Remove-MpThreat", 600)
    SCAN["removing"] = False
    refresh_security()


OPEN = {"security": "start windowsdefender:", "update": "start ms-settings:windowsupdate",
        "uac": "start UserAccountControlSettings.exe", "rdp": "start ms-settings:remotedesktop",
        "diskcleanup": "start cleanmgr.exe", "taskmgr": "start taskmgr.exe /0 /startup",
        "storage": "start ms-settings:storagesense", "apps": "start ms-settings:appsfeatures"}


def do_fix(fid):
    if fid.startswith("open:"):
        c = OPEN.get(fid[5:])
        if c:
            subprocess.Popen(["cmd", "/c", c], creationflags=NOWIN)
        return
    if fid == "defs":
        threading.Thread(target=update_defs, daemon=True).start()
    elif fid == "firewall":
        ps("Set-NetFirewallProfile -Profile Domain,Public,Private -Enabled True")
        refresh_security()
    elif fid == "pua":
        ps("Set-MpPreference -PUAProtection Enabled")
        refresh_security()
    elif fid == "scan:quick" and defender_usable():
        threading.Thread(target=run_scan, args=("quick",), daemon=True).start()


def pick_folder():
    ok, out = ps("Add-Type -AssemblyName System.Windows.Forms; $f=New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
                 "$d=New-Object System.Windows.Forms.FolderBrowserDialog; $d.Description='Choose a folder or drive to scan';"
                 "if($d.ShowDialog($f) -eq 'OK'){ $d.SelectedPath }", 600, sta=True)
    return out if ok and out and os.path.exists(out) else None


def disks():
    out = []
    if not psutil:
        return out
    for p in psutil.disk_partitions(all=False):
        if "cdrom" in p.opts or not p.fstype:
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except Exception:
            continue
        out.append({"name": p.mountpoint, "total": u.total, "used": u.used, "free": u.free, "pct": u.percent})
    return out



# ======================================================================== apps & bloatware
BLOAT = {  # AppX package name prefix -> (friendly name, why)
    "Microsoft.BingNews": ("Microsoft News", "News feed app"),
    "Microsoft.BingWeather": ("Weather", "Weather app"),
    "Microsoft.BingSearch": ("Bing Search", "Web search add-on"),
    "Microsoft.GetHelp": ("Get Help", "Support chat app"),
    "Microsoft.Getstarted": ("Tips", "Windows tips app"),
    "Microsoft.MicrosoftSolitaireCollection": ("Solitaire Collection", "Ad-supported card games"),
    "Microsoft.People": ("People", "Old contacts app"),
    "Microsoft.WindowsFeedbackHub": ("Feedback Hub", "Sends feedback to Microsoft"),
    "Microsoft.ZuneVideo": ("Movies & TV", "Old video store app"),
    "Microsoft.MicrosoftOfficeHub": ("Microsoft 365 (Office) hub", "Office sign-up launcher"),
    "Microsoft.SkypeApp": ("Skype", "Discontinued by Microsoft"),
    "Clipchamp.Clipchamp": ("Clipchamp", "Video editor"),
    "Microsoft.Todos": ("Microsoft To Do", "To-do list app"),
    "MicrosoftTeams": ("Teams (personal)", "Chat app"),
    "MSTeams": ("Teams (personal)", "Chat app"),
    "Microsoft.549981C3F5F10": ("Cortana", "Retired assistant"),
    "Microsoft.WindowsMaps": ("Maps", "Offline maps app"),
    "Microsoft.MixedReality.Portal": ("Mixed Reality Portal", "Only for VR headsets"),
    "Microsoft.Microsoft3DViewer": ("3D Viewer", "3D model viewer"),
    "Microsoft.MSPaint3D": ("Paint 3D", "Retired 3D paint app"),
    "Microsoft.Print3D": ("Print 3D", "3D printing app"),
    "Microsoft.OneConnect": ("Mobile Plans", "Mobile data plans"),
    "Microsoft.PowerAutomateDesktop": ("Power Automate", "Office automation tool"),
    "Microsoft.WindowsSoundRecorder": ("Sound Recorder", "Voice recorder"),
    "Microsoft.WindowsAlarms": ("Clock / Alarms", "Timers and alarms"),
    "Microsoft.Wallet": ("Wallet", "Retired payment app"),
    "Microsoft.Messaging": ("Messaging", "Old SMS app"),
    "Microsoft.OutlookForWindows": ("New Outlook", "Mail app (keep if you use it)"),
    "MicrosoftCorporationII.QuickAssist": ("Quick Assist", "Remote help - often abused by phone scammers"),
    "king.com.": ("Candy Crush games", "Pre-installed ad games"),
    "Disney.": ("Disney+", "Pre-installed streaming app"),
    "Facebook.": ("Facebook", "Pre-installed social app"),
    "BytedancePte.Ltd.TikTok": ("TikTok", "Pre-installed social app"),
    "AmazonVideo.PrimeVideo": ("Prime Video", "Pre-installed streaming app"),
    "5A894077.McAfeeSecurity": ("McAfee (trial)", "Trial antivirus - Defender already protects you"),
    "Microsoft.BingFinance": ("Money", "Finance news"),
    "Microsoft.BingSports": ("Sports", "Sports news"),
    "Microsoft.Advertising.Xaml": ("Ad framework", "Shows ads inside apps"),
}
KEEP_NOTE = {"Microsoft.Xbox": "Keep for gaming (Game Bar, Game Pass, captures)", "Microsoft.GamingApp": "Xbox app - keep for Game Pass"}

APPX_PS = r"""
$ErrorActionPreference='SilentlyContinue'
@(Get-AppxPackage | Where-Object { -not $_.IsFramework -and -not $_.NonRemovable } | ForEach-Object {
  [ordered]@{ name=$_.Name; full=$_.PackageFullName; ver=[string]$_.Version; loc=$_.InstallLocation } }) | ConvertTo-Json -Compress
"""

APPS = {"loading": False, "programs": [], "bloat": [], "ts": 0, "busy": None, "msg": None}


def _prefetch_times():
    """Last-run time per exe name, from Windows' own Prefetch records (needs admin)."""
    out = {}
    for f in glob.glob(expand(W + r"\Prefetch\*.pf")):
        name = os.path.basename(f).rsplit("-", 1)[0].lower()
        try:
            out[name] = max(out.get(name, 0), os.path.getmtime(f))
        except OSError:
            pass
    return out


def _dir_size(path, cap=60000):
    tot = n = 0
    for _, sz in walk_files(path, 0):
        tot += sz
        n += 1
        if n > cap:
            break
    return tot


def list_programs():
    if not IS_WIN:
        return []
    import winreg as w
    pf = _prefetch_times()
    seen, out = set(), []
    keys = [(w.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", w.KEY_WOW64_64KEY),
            (w.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", w.KEY_WOW64_32KEY),
            (w.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", 0)]
    for hive, path, flag in keys:
        try:
            root = w.OpenKey(hive, path, 0, w.KEY_READ | flag)
        except OSError:
            continue
        i = 0
        while True:
            try:
                sub = w.EnumKey(root, i)
            except OSError:
                break
            i += 1
            try:
                with w.OpenKey(root, sub) as k:
                    def g(n):
                        try:
                            return w.QueryValueEx(k, n)[0]
                        except OSError:
                            return None
                    name = g("DisplayName")
                    if not name or g("SystemComponent") == 1 or g("ParentKeyName") or g("ReleaseType") in ("Update", "Hotfix", "Security Update"):
                        continue
                    if re.search(r"^(Microsoft Visual C\+\+|Microsoft \.NET|Windows SDK|vs_|Microsoft Windows Desktop Runtime)", name):
                        continue  # runtimes other apps need - never suggest removing
                    unin = g("UninstallString")
                    if not unin or name.lower() in seen:
                        continue
                    seen.add(name.lower())
                    loc = (g("InstallLocation") or "").strip('" ')
                    if not loc:
                        m = re.search(r'([A-Za-z]:\\[^"]+?)\\[^\\"]+\.exe', g("DisplayIcon") or "")
                        loc = m.group(1) if m else ""
                    last = None
                    if loc and os.path.isdir(loc):
                        exes = [f.lower() for f in os.listdir(loc) if f.lower().endswith(".exe")][:40]
                        times = [pf[e] for e in exes if e in pf]
                        last = max(times) if times else None
                    inst = g("InstallDate")
                    inst_ts = None
                    if inst and re.match(r"^\d{8}$", str(inst)):
                        try:
                            inst_ts = datetime.strptime(str(inst), "%Y%m%d").timestamp()
                        except ValueError:
                            pass
                    size = (g("EstimatedSize") or 0) * 1024
                    out.append({"id": str(len(out)), "name": name, "publisher": g("Publisher") or "",
                                "version": g("DisplayVersion") or "", "size": size, "installed": inst_ts,
                                "last_used": last, "location": loc, "uninstall": unin,
                                "quiet": g("QuietUninstallString")})
            except OSError:
                continue
    return out


def list_bloat():
    pk = as_list(ps_json(APPX_PS, 90))
    out = []
    for p in pk:
        n = p.get("name") or ""
        hit = next((k for k in BLOAT if n.startswith(k)), None)
        if hit:
            out.append({"name": n, "full": p.get("full"), "label": BLOAT[hit][0], "why": BLOAT[hit][1],
                        "size": _dir_size(p["loc"]) if p.get("loc") and os.path.isdir(p["loc"]) else None})
    return out


def refresh_apps():
    if APPS["loading"]:
        return
    APPS["loading"] = True
    try:
        APPS.update(programs=list_programs(), bloat=list_bloat(), ts=time.time())
    except Exception as e:
        log("apps", e)
    finally:
        APPS["loading"] = False


def uninstall_program(it):
    """Launch the program's own uninstaller (you confirm in its window)."""
    cmd = it["uninstall"]
    APPS.update(busy=it["name"], msg=f"Opened the uninstaller for {it['name']} - finish it in its window.")
    try:
        if re.search(r"msiexec", cmd, re.I):
            cmd = re.sub(r"/I\s*{", "/X{", cmd, flags=re.I)
        subprocess.Popen(cmd, shell=True)
    except Exception as e:
        APPS["msg"] = f"Could not start the uninstaller: {e}"
    time.sleep(20)
    APPS["busy"] = None
    refresh_apps()


def remove_bloat(names):
    for n in names:
        b = next((x for x in APPS["bloat"] if x["name"] == n), None)
        if not b:
            continue
        APPS.update(busy=b["label"], msg=f"Removing {b['label']}…")
        ok, out = ps(f"Get-AppxPackage -Name {q(n)} | Remove-AppxPackage", 300)
        if not ok:
            APPS["msg"] = f"{b['label']}: {out[:160]}"
    APPS.update(busy=None, msg=f"Done. Removed apps can be reinstalled from the Microsoft Store any time.")
    refresh_apps()


# ======================================================================== repair tools
TOOLS = {
    "restore": ("Create a restore point", "Checkpoint-Computer -Description 'PC Shield' -RestorePointType MODIFY_SETTINGS; "
                "'Restore point created. You can roll back from Control Panel > Recovery if anything goes wrong.'", 600),
    "dns": ("Flush DNS cache", "Clear-DnsClientCache; 'DNS cache cleared. Fixes some websites not loading.'", 60),
    "sfc": ("Repair Windows system files (SFC)", "::sfc", 3600),
    "dism": ("Repair Windows image (DISM)", "::dism", 3600),
    "disks": ("Check drive health", "Get-PhysicalDisk | ForEach-Object { '{0}: {1} ({2}, {3:N0} GB)' -f $_.FriendlyName, "
              "$_.HealthStatus, $_.MediaType, ($_.Size/1GB) }", 120),
    "hosts": ("Check hosts file for hijacks", "$h=Get-Content \"$env:windir\\System32\\drivers\\etc\\hosts\" | "
              "Where-Object { $_ -match '^\\s*[^#\\s]' }; if($h){ 'Custom entries found (malware sometimes adds these to "
              "redirect sites):'; $h } else { 'Clean - no custom redirects.' }", 60),
    "offline": ("Microsoft Defender Offline scan", "Start-MpWDOScan; 'Restarting to scan before Windows loads…'", 120),
    "winsock": ("Reset network stack", "netsh winsock reset; netsh int ip reset; ipconfig /flushdns; "
                "'Network reset done. Restart your PC to finish.'", 120),
}
TOOL = {"running": None, "label": None, "started": None, "output": "", "done": {}}


def run_tool(tid):
    if TOOL["running"] or tid not in TOOLS:
        return
    label, cmd, to = TOOLS[tid]
    TOOL.update(running=tid, label=label, started=time.time(), output="")
    try:
        if cmd in ("::sfc", "::dism"):
            args = ["sfc", "/scannow"] if cmd == "::sfc" else ["DISM", "/Online", "/Cleanup-Image", "/RestoreHealth"]
            pr = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, creationflags=NOWIN)
            buf = b""
            while True:
                ch = pr.stdout.read(256)
                if not ch:
                    break
                buf += ch
                txt = buf.replace(b"\x00", b"").decode("utf-8", "replace")  # sfc writes UTF-16
                TOOL["output"] = "\n".join(l.strip() for l in re.split(r"[\r\n]+", txt) if l.strip())[-3000:]
            pr.wait(timeout=to)
            ok = pr.returncode == 0
        else:
            ok, out = ps(cmd, to)
            TOOL["output"] = out[-3000:]
    except Exception as e:
        ok = False
        TOOL["output"] += f"\n{e}"
    TOOL["done"][tid] = {"ts": time.time(), "ok": ok, "output": TOOL["output"][-1500:]}
    TOOL["running"] = None

# ======================================================================== web server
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
            with open(os.path.join(HERE, "shield.html"), encoding="utf-8") as f:
                html = f.read().replace("__PCSHIELD_TOKEN__", TOKEN)
            return self.send(html.encode(), "text/html; charset=utf-8")
        if p == "/api/state":
            return self.send(state())
        self.send({"error": "not found"}, code=404)

    def do_POST(self):
        if not self.host_ok() or self.headers.get("X-Token") != TOKEN:
            return self.send({"error": "forbidden"}, code=403)
        p = urllib.parse.urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        go = lambda f, *a: threading.Thread(target=f, args=a, daemon=True).start()
        if p == "/api/scan":
            kind = body.get("kind")
            if kind not in ("quick", "full", "custom"):
                return self.send({"error": "bad kind"}, code=400)
            if not defender_usable():
                return self.send({"error": "Microsoft Defender isn't active on this PC, so scans must be run from your "
                                           "own antivirus app."}, code=409)
            path = expand(body.get("path") or "") or None
            if kind == "custom" and not (path and os.path.exists(path)):
                return self.send({"error": "That folder doesn't exist."}, code=400)
            go(run_scan, kind, path)
        elif p == "/api/scan/cancel":
            go(cancel_scan)
        elif p == "/api/update":
            go(update_defs)
        elif p == "/api/refresh":
            go(refresh_security)
        elif p == "/api/threats/remove":
            go(remove_threats)
        elif p == "/api/threats/hide":
            hide_resolved()
        elif p == "/api/threats/unhide":
            show_hidden()
        elif p == "/api/pickfolder":
            return self.send({"path": pick_folder()})
        elif p == "/api/analyze":
            go(analyze, body.get("mode", "quick"), body.get("only"))
        elif p == "/api/clean":
            ids = [c for c in body.get("ids", []) if any(c == x[0] for x in CATEGORIES)]
            go(clean, ids)
        elif p == "/api/large":
            go(find_large)
        elif p in ("/api/large/delete", "/api/reveal"):
            path = body.get("path")
            allowed = {f["path"] for f in LARGE["files"]} | {(LARGE.get("old_downloads") or {}).get("path")}
            if path not in allowed:
                return self.send({"error": "not allowed"}, code=403)
            if p == "/api/reveal":
                subprocess.Popen(["explorer", "/select,", path] if os.path.isfile(path) else ["explorer", path])
            else:
                ok = recycle_file(path)
                if ok:
                    LARGE["files"] = [f for f in LARGE["files"] if f["path"] != path]
                return self.send({"ok": ok})
        elif p == "/api/startup":
            it = next((x for x in STARTUP["items"] if x["id"] == body.get("id")), None)
            if not it:
                return self.send({"error": "not found"}, code=404)
            try:
                set_startup(it, bool(body.get("enabled")))
                it["enabled"] = bool(body.get("enabled"))
            except OSError as e:
                return self.send({"error": str(e)}, code=500)
        elif p == "/api/apps":
            go(refresh_apps)
        elif p == "/api/apps/uninstall":
            it = next((x for x in APPS["programs"] if x["id"] == body.get("id")), None)
            if not it:
                return self.send({"error": "not found"}, code=404)
            go(uninstall_program, it)
        elif p == "/api/bloat/remove":
            go(remove_bloat, [str(n) for n in body.get("names", [])])
        elif p == "/api/tool":
            if body.get("id") not in TOOLS:
                return self.send({"error": "unknown tool"}, code=400)
            go(run_tool, body.get("id"))
        elif p == "/api/fix":
            do_fix(str(body.get("id", "")))
        elif p == "/api/open":
            do_fix("open:" + str(body.get("target", "")))
        else:
            return self.send({"error": "not found"}, code=404)
        self.send({"ok": True})


def state():
    if time.time() - STARTUP["ts"] > 30:
        STARTUP.update(items=list_startup(), ts=time.time())
    d = (SEC["raw"] or {}).get("defender") or {}
    return {"ts": time.time(), "host": platform.node(), "os": (SEC["raw"] or {}).get("os") or platform.platform(),
            "admin": is_admin(), "security": {"items": SEC["items"], "score": SEC["score"], "ts": SEC["ts"],
                                              "loading": SEC["loading"], "defender": d,
                                              "products": (SEC["raw"] or {}).get("av_products") or [],
                                              "defender_usable": defender_usable()},
            "threats": SEC["threats"], "active_threats": SEC.get("active_threats", 0), "scan": SCAN, "clean": CLEAN, "large": LARGE, "startup": STARTUP["items"],
            "disks": disks(), "history": HIST, "apps": APPS, "tool": TOOL,
            "tools": [{"id": k, "label": v[0]} for k, v in TOOLS.items()]}


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin()) if IS_WIN else os.geteuid() == 0
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8780)
    a = ap.parse_args()
    threading.Thread(target=refresh_security, daemon=True).start()
    threading.Thread(target=refresh_apps, daemon=True).start()

    def periodic():
        while True:
            time.sleep(300)
            if not SCAN["running"]:
                refresh_security()

    threading.Thread(target=periodic, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    if sys.stdout:
        print(f"PC Shield running -> http://localhost:{a.port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
