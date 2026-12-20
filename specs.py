"""
My PC: the exact make and model of every part in this computer (like HWiNFO's summary).
Serial numbers are deliberately left out.
"""
import json, os, re, subprocess, threading, time

IS_WIN = os.name == "nt"
NOWIN = 0x08000000 if IS_WIN else 0

SPECS_PS = r"""
$ErrorActionPreference='SilentlyContinue'
function S($s){ if($s){ ([string]$s).Trim() } else { $null } }
function D($a){ if($a){ (-join ($a | Where-Object { $_ -ne 0 } | ForEach-Object { [char]$_ })).Trim() } else { $null } }
$cs=Get-CimInstance Win32_ComputerSystem; $os=Get-CimInstance Win32_OperatingSystem
$cpu=@(Get-CimInstance Win32_Processor | ForEach-Object { [ordered]@{ name=(S $_.Name); maker=(S $_.Manufacturer); cores=$_.NumberOfCores; threads=$_.NumberOfLogicalProcessors;
  mhz=$_.MaxClockSpeed; socket=(S $_.SocketDesignation); l2=$_.L2CacheSize; l3=$_.L3CacheSize } })
$vram=@{}
Get-ChildItem 'HKLM:\SYSTEM\ControlSet001\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}' | ForEach-Object {
  $p=Get-ItemProperty $_.PSPath; if($p.DriverDesc -and $p.'HardwareInformation.qwMemorySize'){ $vram[[string]$p.DriverDesc]=[int64]$p.'HardwareInformation.qwMemorySize' } }
$gpu=@(Get-CimInstance Win32_VideoController | Where-Object { $_.Name -notmatch 'Basic Display|Remote|Virtual|Parsec|Meta' } | ForEach-Object {
  $m=$vram[[string]$_.Name]; if(-not $m -and $_.AdapterRAM -gt 0){ $m=[int64][uint32]$_.AdapterRAM }
  [ordered]@{ name=(S $_.Name); maker=(S $_.AdapterCompatibility); vram=$m; driver=(S $_.DriverVersion); res="$($_.CurrentHorizontalResolution) x $($_.CurrentVerticalResolution)"; hz=$_.CurrentRefreshRate } })
$bb=Get-CimInstance Win32_BaseBoard; $bios=Get-CimInstance Win32_BIOS
$board=[ordered]@{ maker=(S $bb.Manufacturer); model=(S $bb.Product); rev=(S $bb.Version); bios=(S $bios.SMBIOSBIOSVersion); bios_maker=(S $bios.Manufacturer);
  bios_date=$(if($bios.ReleaseDate){([DateTimeOffset]$bios.ReleaseDate).ToUnixTimeSeconds()}else{$null}) }
$ram=@(Get-CimInstance Win32_PhysicalMemory | ForEach-Object { [ordered]@{ slot=(S $_.DeviceLocator); bank=(S $_.BankLabel); maker=(S $_.Manufacturer); part=(S $_.PartNumber);
  size=[int64]$_.Capacity; speed=$_.ConfiguredClockSpeed; rated=$_.Speed; type=$_.SMBIOSMemoryType; volts=$_.ConfiguredVoltage } })
$slots=(Get-CimInstance Win32_PhysicalMemoryArray | Measure-Object -Property MemoryDevices -Sum).Sum
$disks=@(Get-PhysicalDisk | ForEach-Object { [ordered]@{ name=(S $_.FriendlyName); media=[string]$_.MediaType; bus=[string]$_.BusType; size=[int64]$_.Size; health=[string]$_.HealthStatus } })
$mons=@(Get-CimInstance -Namespace root\wmi -ClassName WmiMonitorID | ForEach-Object { [ordered]@{ name=(D $_.UserFriendlyName); maker=(D $_.ManufacturerName); year=$_.YearOfManufacture } })
$net=@(Get-NetAdapter -Physical | ForEach-Object { [ordered]@{ name=(S $_.InterfaceDescription); kind=$(if($_.PhysicalMediaType -match '802.11|Wireless'){'Wi-Fi'}elseif($_.PhysicalMediaType -match 'Bluetooth'){'Bluetooth'}else{'Ethernet'}); speed=(S $_.LinkSpeed); up=($_.Status -eq 'Up') } })
$audio=@(Get-CimInstance Win32_SoundDevice | Where-Object { $_.Status -eq 'OK' } | ForEach-Object { S $_.Name } | Select-Object -Unique)
$tpm=$null; try { $t=Get-Tpm; $tpm=[ordered]@{ present=$t.TpmPresent; ready=$t.TpmReady } } catch {}
$sb=$null; try { $sb=Confirm-SecureBootUEFI } catch {}
[ordered]@{ pc=[ordered]@{ maker=(S $cs.Manufacturer); model=(S $cs.Model); name=$env:COMPUTERNAME; ram=[int64]$cs.TotalPhysicalMemory };
  os=[ordered]@{ name=(S $os.Caption); ver=(S $os.Version); build=(S $os.BuildNumber); arch=(S $os.OSArchitecture);
    display=(Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').DisplayVersion;
    installed=$(if($os.InstallDate){([DateTimeOffset]$os.InstallDate).ToUnixTimeSeconds()}else{$null}) };
  cpu=$cpu; gpu=$gpu; board=$board; ram=$ram; ram_slots=$slots; disks=$disks; monitors=$mons; net=$net; audio=$audio; tpm=$tpm; secureboot=$sb } | ConvertTo-Json -Depth 5 -Compress
"""
MEMTYPE = {20: "DDR", 21: "DDR2", 24: "DDR3", 26: "DDR4", 34: "DDR5", 35: "LPDDR5"}
RAM_MAKERS = {"00CE": "Samsung", "80CE": "Samsung", "00AD": "SK hynix", "80AD": "SK hynix", "002C": "Micron", "802C": "Micron",
              "04CD": "G.Skill", "029E": "Corsair", "0198": "Kingston", "04F1": "Kingston", "059B": "Crucial", "859B": "Crucial",
              "04CB": "ADATA", "0B4C": "TeamGroup", "04EF": "TeamGroup", "0D9B": "Crucial"}

STATE = {"data": None, "scanning": False, "ts": None, "error": None, "text": None}


def _gb(b):
    return round(b / 2**30) if b else None


def _clean(d):
    """Tidy up what Windows reports (padding, generic names, vendor codes)."""
    for k in ("cpu", "gpu", "ram", "disks", "monitors", "net", "audio"):
        v = d.get(k)
        d[k] = v if isinstance(v, list) else [] if v is None else [v]
    for r in d.get("ram") or []:
        m = (r.get("maker") or "").upper().replace("0X", "")
        r["maker"] = RAM_MAKERS.get(m[:4], r.get("maker"))
        r["type_txt"] = MEMTYPE.get(r.get("type"), "")
    for c in d.get("cpu") or []:
        c["name"] = re.sub(r"\s+", " ", c.get("name") or "").replace("(R)", "").replace("(TM)", "").strip()
    for g in d.get("disks") or []:
        bus, media = g.get("bus") or "", g.get("media") or ""
        g["type"] = "NVMe SSD" if bus == "NVMe" else "SSD" if media == "SSD" else "Hard drive" if media == "HDD" else (bus or media or "Drive")
    return d


def as_text(d):
    """Plain-text spec sheet for the Copy button."""
    L = []
    pc, os_ = d.get("pc") or {}, d.get("os") or {}
    for c in d.get("cpu") or []:
        L.append(f"CPU:          {c.get('name')} ({c.get('cores')} cores / {c.get('threads')} threads)")
    for g in d.get("gpu") or []:
        L.append(f"GPU:          {g.get('name')}" + (f" ({_gb(g.get('vram'))} GB)" if g.get("vram") else ""))
    b = d.get("board") or {}
    L.append(f"Motherboard:  {b.get('maker')} {b.get('model')}  (BIOS {b.get('bios')})")
    ram = d.get("ram") or []
    if ram:
        tot = sum(r.get("size") or 0 for r in ram)
        r0 = ram[0]
        L.append(f"RAM:          {_gb(tot)} GB {r0.get('type_txt')} {r0.get('speed') or ''} MT/s ({len(ram)} x {_gb(r0.get('size'))} GB"
                 f" {r0.get('maker') or ''} {r0.get('part') or ''})".replace("  ", " "))
    for k in d.get("disks") or []:
        L.append(f"Storage:      {k.get('name')} ({round((k.get('size') or 0) / 1e9)} GB {k.get('type')})")
    for m in d.get("monitors") or []:
        L.append(f"Display:      {m.get('name') or 'Monitor'}")
    for n in d.get("net") or []:
        L.append(f"Network:      {n.get('name')} ({n.get('kind')})")
    L.append(f"Windows:      {os_.get('name')} {os_.get('display') or ''} (build {os_.get('build')})")
    return "\n".join(L)


def scan():
    if STATE["scanning"]:
        return
    STATE.update(scanning=True, error=None)
    try:
        if not IS_WIN:
            raise ValueError("My PC reads hardware details from Windows")
        r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", SPECS_PS],
                           capture_output=True, text=True, timeout=120, creationflags=NOWIN, errors="replace")
        d = _clean(json.loads((r.stdout or "").strip() or "{}"))
        if not d:
            raise ValueError("Windows didn't return hardware details")
        STATE.update(data=d, text=as_text(d), ts=time.time())
    except Exception as e:
        STATE["error"] = str(e)
    finally:
        STATE["scanning"] = False


def state():
    if STATE["data"] is None and not STATE["scanning"] and not STATE["error"]:
        threading.Thread(target=scan, daemon=True).start()
    return STATE
