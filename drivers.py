"""
Drivers: one-click checks for your graphics driver and the rest of your PC's drivers.

  * GPU      - installed NVIDIA driver vs. the newest Game Ready driver for your card (NVIDIA's own lookup service)
  * Windows  - driver updates Windows Update has for this PC (search, then install the ones you pick)
  * Problems - devices with a missing or broken driver (the yellow "!" in Device Manager)
  * Key drivers - graphics, network, audio and chipset driver versions and their age
Nothing here installs anything until you click.
"""
import json, os, re, subprocess, threading, time, urllib.parse, urllib.request

IS_WIN = os.name == "nt"
NOWIN = 0x08000000 if IS_WIN else 0
GPU_DATA = "https://raw.githubusercontent.com/ZenitH-AT/nvidia-data/main/gpu-data.json"  # card name -> NVIDIA product id
NV_LOOKUP = ("https://gfwsl.geforce.com/services_toolkit/services/com/nvidia/services/AjaxDriverService.php"
             "?func=DriverManualLookup&pfid={pfid}&osID=57&languageCode=1033&beta=0&isWHQL=1&dch=1&upCRD=0"
             "&sort1=0&numberOfResults=1")
# fallback if the list above can't be downloaded
PFID = {"GeForce RTX 4070 Ti SUPER": "1040", "GeForce RTX 4070 Ti": "1001", "GeForce RTX 4070 SUPER": "1039",
        "GeForce RTX 4070": "1015", "GeForce RTX 4080 SUPER": "1041", "GeForce RTX 4080": "999",
        "GeForce RTX 4090": "995", "GeForce RTX 4060 Ti": "1022", "GeForce RTX 4060": "1023"}
NV_APP = [r"%ProgramFiles%\NVIDIA Corporation\NVIDIA App\CEF\NVIDIA App.exe",
          r"%ProgramFiles%\NVIDIA Corporation\NVIDIA GeForce Experience\NVIDIA GeForce Experience.exe"]

STATE = {"gpu": None, "gpu_checking": False, "gpu_error": None,
         "wu": {"searching": False, "installing": False, "updates": None, "searched": None, "error": None,
                "result": None, "progress": None},
         "devices": None, "key": None, "scanned": None, "scanning": False}


def ps_json(script, timeout=120):
    if not IS_WIN:
        return None
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                           capture_output=True, text=True, timeout=timeout, creationflags=NOWIN, errors="replace")
        out = (r.stdout or "").strip()
        return json.loads(out) if out else None
    except Exception:
        return None


def as_list(x):
    return x if isinstance(x, list) else [] if x is None else [x]


def nv_version(wmi_ver):
    """Windows shows NVIDIA drivers as 32.0.15.6636; NVIDIA calls that 566.36."""
    d = re.sub(r"\D", "", wmi_ver or "")
    return f"{int(d[-5:-2])}.{d[-2:]}" if len(d) >= 5 else None


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 PCCommandCenter"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(4 * 2**20)


# ------------------------------------------------------------------ GPU
GPU_PS = r"""
$ErrorActionPreference='SilentlyContinue'
@(Get-CimInstance Win32_VideoController | ForEach-Object { [ordered]@{ name=$_.Name; ver=$_.DriverVersion;
  date=$(if($_.DriverDate){([DateTimeOffset]$_.DriverDate).ToUnixTimeSeconds()}else{$null}); pnp=$_.PNPDeviceID } }) | ConvertTo-Json -Compress
"""


def _nv_date(s):
    """NVIDIA writes dates like 'Tue Dec 01, 2026'."""
    import datetime
    for f in ("%a %b %d, %Y", "%Y-%m-%d", "%b %d, %Y"):
        try:
            return datetime.datetime.strptime((s or "").strip(), f).timestamp()
        except ValueError:
            pass
    return None


def check_gpu():
    if STATE["gpu_checking"]:
        return
    STATE.update(gpu_checking=True, gpu_error=None)
    try:
        cards = [c for c in as_list(ps_json(GPU_PS, 60)) if c.get("name")]
        nv = next((c for c in cards if "nvidia" in c["name"].lower()), None)
        main = nv or next((c for c in cards if not re.search(r"basic|remote|virtual|parsec", c["name"], re.I)), None)
        if not main:
            raise ValueError("No graphics card found")
        g = {"name": main["name"], "vendor": "NVIDIA" if nv else ("AMD" if re.search("amd|radeon", main["name"], re.I)
                                                                    else "Intel" if "intel" in main["name"].lower() else "Other"),
             "installed": nv_version(main.get("ver")) if nv else main.get("ver"), "installed_date": main.get("date"),
             "latest": None, "latest_date": None, "latest_name": None, "download": None, "notes_url": None,
             "up_to_date": None, "nv_app": bool(nv_app_path()), "checked": time.time()}
        if nv:
            try:
                short = re.sub(r"^NVIDIA\s+", "", main["name"]).strip()
                pfid = None
                try:
                    data = json.loads(_get(GPU_DATA))
                    pfid = (data.get("desktop") or {}).get(short) or (data.get("notebook") or {}).get(short)
                except Exception:
                    pass
                pfid = pfid or PFID.get(short)
                if not pfid:
                    raise ValueError(f"NVIDIA doesn't list {short} in its lookup")
                info = json.loads(_get(NV_LOOKUP.format(pfid=pfid)))
                d = ((info.get("IDS") or [{}])[0] or {}).get("downloadInfo") or {}
                if not d.get("Version"):
                    raise ValueError("NVIDIA's driver service didn't answer as expected")
                g.update(latest=d["Version"], latest_date=_nv_date(d.get("ReleaseDateTime")),
                         latest_name=urllib.parse.unquote(d.get("Name") or "Game Ready Driver"),
                         download=d.get("DownloadURL"), notes_url=d.get("DetailsURL"))
                vt = lambda v: tuple(int(x) for x in re.findall(r"\d+", v or "0"))
                g["up_to_date"] = vt(g["installed"]) >= vt(g["latest"])
            except Exception as e:
                STATE["gpu_error"] = f"Couldn't reach NVIDIA to compare versions ({e}). The NVIDIA App can still check."
        STATE["gpu"] = g
    except Exception as e:
        STATE["gpu_error"] = str(e)
    finally:
        STATE["gpu_checking"] = False


def nv_app_path():
    for p in NV_APP:
        p = os.path.expandvars(p)
        if os.path.exists(p):
            return p
    return None


# ------------------------------------------------------------------ devices + key drivers
SCAN_PS = r"""
$ErrorActionPreference='SilentlyContinue'
$bad=@(Get-CimInstance Win32_PnPEntity -Filter "ConfigManagerErrorCode<>0" | Where-Object { $_.ConfigManagerErrorCode -notin 22,45 } |
  ForEach-Object { [ordered]@{ name=$(if($_.Name){$_.Name}else{$_.DeviceID}); cls=$_.PNPClass; code=$_.ConfigManagerErrorCode } })
$key=@(Get-CimInstance Win32_PnPSignedDriver | Where-Object { $_.DeviceClass -in 'DISPLAY','NET','MEDIA','SYSTEM' -and $_.DeviceName -and $_.DriverProviderName -notmatch '^(Microsoft|\(Standard)' } |
  Sort-Object DeviceClass,DeviceName -Unique | Select-Object -First 40 | ForEach-Object { [ordered]@{ name=$_.DeviceName; cls=$_.DeviceClass;
  ver=$_.DriverVersion; maker=$_.DriverProviderName; date=$(if($_.DriverDate){([DateTimeOffset]$_.DriverDate).ToUnixTimeSeconds()}else{$null}) } })
[ordered]@{ bad=$bad; key=$key } | ConvertTo-Json -Depth 4 -Compress
"""
PROBLEM = {1: "Not set up correctly", 3: "Driver may be corrupted", 10: "Can't start", 18: "Needs reinstalling",
           24: "Not present or not working", 28: "No driver installed", 31: "Not working properly", 43: "Stopped (reported a problem)",
           45: "Not connected", 52: "Driver isn't signed"}


def scan_devices():
    if STATE["scanning"]:
        return
    STATE["scanning"] = True
    try:
        r = ps_json(SCAN_PS, 120) or {}
        bad = as_list(r.get("bad"))
        for b in bad:
            b["problem"] = PROBLEM.get(b.get("code"), f"Problem code {b.get('code')}")
        CLS = {"DISPLAY": "Graphics", "NET": "Network", "MEDIA": "Audio", "SYSTEM": "Chipset / system"}
        key = as_list(r.get("key"))
        for k in key:
            k["cls_txt"] = CLS.get((k.get("cls") or "").upper(), k.get("cls"))
        STATE.update(devices=bad, key=key, scanned=time.time())
    finally:
        STATE["scanning"] = False


# ------------------------------------------------------------------ Windows Update drivers
WU_SEARCH = r"""
$ErrorActionPreference='Stop'
try {
  $s=New-Object -ComObject Microsoft.Update.Session; $s.ClientApplicationID='PC Command Center'
  $r=$s.CreateUpdateSearcher().Search("IsInstalled=0 and Type='Driver' and IsHidden=0")
  $o=@(foreach($u in $r.Updates){ [ordered]@{ id=$u.Identity.UpdateID; title=$u.Title; cls=$u.DriverClass; maker=$u.DriverManufacturer;
     model=$u.DriverModel; date=$(if($u.DriverVerDate){([DateTimeOffset]$u.DriverVerDate).ToUnixTimeSeconds()}else{$null}); size=[int64]$u.MaxDownloadSize } })
  [ordered]@{ ok=$true; updates=$o } | ConvertTo-Json -Depth 4 -Compress
} catch { [ordered]@{ ok=$false; error=$_.Exception.Message } | ConvertTo-Json -Compress }
"""
WU_INSTALL = r"""
$ErrorActionPreference='Stop'
try {
  $want=@(%IDS%)
  $s=New-Object -ComObject Microsoft.Update.Session; $s.ClientApplicationID='PC Command Center'
  $r=$s.CreateUpdateSearcher().Search("IsInstalled=0 and Type='Driver' and IsHidden=0")
  $c=New-Object -ComObject Microsoft.Update.UpdateColl
  foreach($u in $r.Updates){ if($want -contains $u.Identity.UpdateID){ if(-not $u.EulaAccepted){$u.AcceptEula()}; [void]$c.Add($u) } }
  if($c.Count -eq 0){ throw 'Those updates are no longer offered' }
  $d=$s.CreateUpdateDownloader(); $d.Updates=$c; [void]$d.Download()
  $i=$s.CreateUpdateInstaller(); $i.Updates=$c; $res=$i.Install()
  [ordered]@{ ok=$true; code=$res.ResultCode; reboot=$res.RebootRequired; count=$c.Count } | ConvertTo-Json -Compress
} catch { [ordered]@{ ok=$false; error=$_.Exception.Message } | ConvertTo-Json -Compress }
"""


def wu_search():
    w = STATE["wu"]
    if w["searching"] or w["installing"]:
        return
    w.update(searching=True, error=None)
    try:
        r = ps_json(WU_SEARCH, 600) if IS_WIN else {"ok": True, "updates": []}
        if not r or not r.get("ok"):
            raise ValueError((r or {}).get("error") or "Windows Update didn't answer")
        w.update(updates=as_list(r.get("updates")), searched=time.time())
    except Exception as e:
        w["error"] = f"Couldn't check Windows Update: {e}"
    finally:
        w["searching"] = False


def wu_install(ids):
    w = STATE["wu"]
    ids = [i for i in ids if re.fullmatch(r"[0-9a-fA-F-]{36}", str(i))]
    if w["installing"] or not ids:
        return
    w.update(installing=True, error=None, result=None, progress=f"Downloading and installing {len(ids)} driver(s)…")
    try:
        r = ps_json(WU_INSTALL.replace("%IDS%", ",".join(f"'{i}'" for i in ids)), 3600)
        if not r or not r.get("ok"):
            raise ValueError((r or {}).get("error") or "Windows Update didn't answer")
        ok = r.get("code") in (2, 3)  # succeeded / succeeded with errors
        w["result"] = {"ok": ok, "reboot": bool(r.get("reboot")), "count": r.get("count"),
                       "msg": ("Installed" if ok else "Windows Update couldn't install them") +
                              (". Restart your PC to finish." if r.get("reboot") else ".")}
    except Exception as e:
        w["error"] = f"Install failed: {e}"
    finally:
        w.update(installing=False, progress=None)
    threading.Thread(target=wu_search, daemon=True).start()


# ------------------------------------------------------------------ open things (as you, not as admin)
def open_target(what):
    g = STATE.get("gpu") or {}
    if what == "nvidia_app":
        p = nv_app_path()
        if p:
            subprocess.Popen(["explorer.exe", p], creationflags=NOWIN)
            return True
        what = "nvidia_site"
    url = {"download": g.get("download"), "notes": g.get("notes_url"),
           "nvidia_site": "https://www.nvidia.com/en-us/geforce/drivers/",
           "amd_site": "https://www.amd.com/en/support/download/drivers.html",
           "intel_site": "https://www.intel.com/content/www/us/en/support/detect.html",
           "windows_update": "ms-settings:windowsupdate-optionalupdates",
           "devmgmt": None}.get(what)
    if what == "devmgmt":
        subprocess.Popen(["mmc.exe", "devmgmt.msc"], creationflags=NOWIN)
        return True
    if url and re.match(r"^(https://[\w.-]+\.(nvidia|amd|intel)\.com/|ms-settings:)", url):
        subprocess.Popen(["explorer.exe", url], creationflags=NOWIN)
        return True
    return False


def check_all():
    for f in (check_gpu, scan_devices):
        threading.Thread(target=f, daemon=True).start()


def state():
    return STATE
