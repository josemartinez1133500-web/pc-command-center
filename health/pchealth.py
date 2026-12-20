#!/usr/bin/env python3
"""
PC Health Dashboard - local hardware monitor with gaming tracking and weekly reports.

    python pchealth.py              # start monitor + dashboard at http://localhost:8777
    python pchealth.py --lan        # also reachable from your phone on the same Wi-Fi
    python pchealth.py --demo       # simulated PC (no sensors needed) - for a preview
    python pchealth.py --report     # build (and email, if set up) the weekly report now

Sensor sources, best first:
  1. LibreHardwareMonitor's built-in web server (Windows: CPU per-core temps, GPU hotspot,
     fans, motherboard voltages, DIMM temps, NVMe temps, supported PSUs).
  2. nvidia-smi (NVIDIA GPU temps without admin rights).
  3. psutil (CPU/RAM/disk/network everywhere; temps and fans on Linux).
"""
import argparse, json, math, os, platform, random, re, smtplib, socket, sqlite3, subprocess
import sys, threading, time, urllib.request, urllib.parse
from collections import deque
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

try:
    import psutil
except ImportError:
    psutil = None

HERE = os.path.dirname(os.path.abspath(__file__))
IS_WIN = platform.system() == "Windows"
NOWIN = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW: no console flashes for ping/nvidia-smi


def _merge(base, over):
    """Your settings on top of the defaults, so a setting added in a newer version is never missing."""
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def load_config():
    cfg = {}
    for name in ("config.default.json", "config.json"):
        try:
            with open(os.path.join(HERE, name), encoding="utf-8-sig") as f:
                cfg = _merge(cfg, json.load(f))
        except FileNotFoundError:
            pass
        except Exception as e:  # a damaged settings file must not stop the app
            sys.stderr and print("config:", name, e, file=sys.stderr)
    return cfg


CFG = load_config()

# ---------------------------------------------------------------- status logic
LEVELS = ["Ideal", "Good", "Risky", "Danger"]


def load_state(load_pct):
    ls = CFG["thresholds"]["load_state"]
    if load_pct is None or load_pct < ls["idle_below"]:
        return "idle"
    return "low" if load_pct < ls["low_below"] else "max"


def temp_level(kind, temp, load_pct):
    """Return 0..3 (Ideal..Danger) using the row of the chart that matches current load."""
    if temp is None:
        return None
    a, b, c = CFG["thresholds"][kind][load_state(load_pct)]
    return 0 if temp < a else 1 if temp < b else 2 if temp < c else 3


def fnum(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(v))
    return float(m.group(0).replace(",", ".")) if m else None


def avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


# ---------------------------------------------------------------- LibreHardwareMonitor
HW_IMG = {"cpu.png": "cpu", "nvidia.png": "gpu", "ati.png": "gpu", "amd.png": "gpu", "intel.png": "gpu",
          "mainboard.png": "board", "chip.png": "board", "ram.png": "ram", "hdd.png": "disk",
          "nic.png": "net", "power.png": "psu", "psu.png": "psu", "bigng.png": "board"}


def classify_sid(sid):
    s = (sid or "").lower()
    for pre, cls in (("/intelcpu", "cpu"), ("/amdcpu", "cpu"), ("/gpu", "gpu"), ("/lpc", "board"),
                     ("/mainboard", "board"), ("/ram", "ram"), ("/memory", "ram"), ("/nvme", "disk"),
                     ("/hdd", "disk"), ("/ssd", "disk"), ("/storage", "disk"), ("/psu", "psu"),
                     ("/corsair", "psu"), ("/nic", "net"), ("/network", "net"), ("/embedded", "board")):
        if s.startswith(pre):
            return cls
    return None


def read_lhm():
    """Flatten LHM data.json to a list of sensors: {cls, hw, group, name, value, max, sid}."""
    with urllib.request.urlopen(CFG["lhm_url"], timeout=1.5) as r:
        root = json.loads(r.read().decode("utf-8", "replace"))
    out = []

    def walk(node, cls, hw, group, depth):
        kids = node.get("Children") or []
        img = os.path.basename(node.get("ImageURL", "") or "").lower()
        if kids and img in HW_IMG and not (img == "chip.png" and cls == "board"):
            cls, hw = HW_IMG[img], node.get("Text")
            if any(k in (hw or "").lower() for k in ("psu", "corsair hx", "corsair rm", "seasonic", "nzxt e")):
                cls = "psu"
        if not kids and node.get("Value") not in (None, ""):
            c = classify_sid(node.get("SensorId")) or cls
            if c == "board" and re.search(r"dimm|ddr", (hw or "") + node.get("Text", ""), re.I):
                c = "ram"
            out.append({"cls": c, "hw": hw, "group": group, "name": node.get("Text", ""),
                        "value": fnum(node.get("Value")), "max": fnum(node.get("Max")),
                        "sid": node.get("SensorId"), "unit": re.sub(r"[-\d.,\s]", "", str(node.get("Value")))})
            return
        for k in kids:
            g = node.get("Text") if node.get("Text") in GROUPS else group
            walk(k, cls, hw, g, depth + 1)

    walk(root, None, None, None, 0)
    return out


GROUPS = {"Temperatures", "Fans", "Load", "Clocks", "Powers", "Voltages", "Data", "SmallData",
          "Controls", "Levels", "Throughput", "Currents", "Factors", "Energy", "Noise", "Timing"}


WMI_GROUP = {"Temperature": "Temperatures", "Fan": "Fans", "Load": "Load", "Clock": "Clocks", "Power": "Powers",
             "Voltage": "Voltages", "SmallData": "SmallData", "Data": "Data", "Control": "Controls", "Level": "Levels",
             "Throughput": "Throughput", "Current": "Currents"}
WMI_PS = ("$ErrorActionPreference='Stop';$h=@{};"
          "Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Hardware | ForEach-Object { $h[$_.Identifier]=$_.Name };"
          "Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Sensor | ForEach-Object { "
          "[pscustomobject]@{i=$_.Identifier;p=$_.Parent;hw=$h[$_.Parent];t=[string]$_.SensorType;n=$_.Name;v=$_.Value;m=$_.Max} }"
          " | ConvertTo-Json -Compress")


def read_lhm_wmi():
    """Backup path: LibreHardwareMonitor also publishes its sensors through Windows WMI,
    which works even when its web server option is off."""
    if not IS_WIN:
        raise RuntimeError("not windows")
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WMI_PS], capture_output=True,
                         text=True, timeout=8, creationflags=NOWIN)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError("LHM WMI not available")
    rows = json.loads(out.stdout)
    if isinstance(rows, dict):
        rows = [rows]
    hw_cls = {}
    sensors = []
    for r in rows:
        cls = classify_sid(r.get("i")) or classify_sid(r.get("p"))
        hw = r.get("hw") or ""
        if cls == "board" and re.search(r"dimm|ddr", hw + (r.get("n") or ""), re.I):
            cls = "ram"
        if cls is None and re.search(r"psu|corsair (hx|rm|ax)", hw, re.I):
            cls = "psu"
        sensors.append({"cls": cls, "hw": hw, "group": WMI_GROUP.get(r.get("t"), r.get("t")), "name": r.get("n") or "",
                        "value": fnum(r.get("v")), "max": fnum(r.get("m")), "sid": r.get("i"), "unit": ""})
    # motherboard sensors live on a Super-I/O chip; name them after the board, like the web view does
    board = next((s["hw"] for s in sensors if (s["sid"] or "").startswith("/mainboard")), None)
    if board:
        for s in sensors:
            if (s["sid"] or "").startswith("/lpc"):
                s["hw"] = board
    return sensors


def pick(sensors, cls, group, patterns, exclude=None):
    for p in patterns:
        for s in sensors:
            if s["cls"] == cls and s["group"] == group and re.search(p, s["name"], re.I):
                if exclude and re.search(exclude, s["name"], re.I):
                    continue
                return s["value"]
    return None


def from_lhm(sensors, snap):
    cpu, gpu = snap["cpu"], snap["gpu"]
    cpu["name"] = next((s["hw"] for s in sensors if s["cls"] == "cpu"), cpu.get("name"))
    cpu["temp"] = pick(sensors, "cpu", "Temperatures",
                       [r"^Core \(Tctl/Tdie\)$", r"^CPU Package$", r"^Package$", r"Tctl", r"Tdie", r"Core Max", r"Core Average"])
    core_t = [s for s in sensors if s["cls"] == "cpu" and s["group"] == "Temperatures"
              and re.match(r"^(P-|E-)?Core #?\d+$", s["name"], re.I)]
    ccd_t = [s for s in sensors if s["cls"] == "cpu" and s["group"] == "Temperatures" and re.match(r"^CCD ?\d", s["name"], re.I)]
    core_l = {s["name"].replace("CPU ", ""): s["value"] for s in sensors if s["cls"] == "cpu" and s["group"] == "Load"
              and re.match(r"^CPU (P-|E-)?Core #?\d+$", s["name"], re.I)}
    core_c = {s["name"]: s["value"] for s in sensors if s["cls"] == "cpu" and s["group"] == "Clocks"
              and re.match(r"^(P-|E-)?Core #?\d+$", s["name"], re.I)}
    if core_t:
        cpu["cores"] = [{"name": s["name"], "temp": s["value"], "load": core_l.get(s["name"]),
                         "clock": core_c.get(s["name"])} for s in core_t]
    elif core_l:  # AMD exposes only Tctl/CCD temps; show CCD temps + per-core load and clock
        cpu["cores"] = [{"name": s["name"], "temp": s["value"], "load": None, "clock": None} for s in ccd_t] + \
                       [{"name": n, "temp": None, "load": v, "clock": core_c.get(n)} for n, v in core_l.items()]
    cpu["load"] = pick(sensors, "cpu", "Load", [r"^CPU Total$"]) or cpu.get("load")
    cpu["clock_mhz"] = avg(core_c.values()) or cpu.get("clock_mhz")
    cpu["power_w"] = pick(sensors, "cpu", "Powers", [r"^(CPU )?Package$", r"Package", r"Core"])
    cpu["voltage"] = pick(sensors, "cpu", "Voltages", [r"Core \(SVI|VID|Core$|Vcore"])

    if any(s["cls"] == "gpu" for s in sensors):
        gpu["name"] = next((s["hw"] for s in sensors if s["cls"] == "gpu"), None)
        gpu["temp"] = pick(sensors, "gpu", "Temperatures", [r"^GPU Core$", r"GPU"])
        gpu["hotspot"] = pick(sensors, "gpu", "Temperatures", [r"Hot ?Spot"])
        gpu["mem_temp"] = pick(sensors, "gpu", "Temperatures", [r"Memory"])
        gpu["load"] = pick(sensors, "gpu", "Load", [r"^GPU Core$", r"^D3D 3D$", r"GPU"])
        gpu["clock_mhz"] = pick(sensors, "gpu", "Clocks", [r"^GPU Core$", r"Core"])
        gpu["mem_clock_mhz"] = pick(sensors, "gpu", "Clocks", [r"Memory"])
        gpu["power_w"] = pick(sensors, "gpu", "Powers", [r"^GPU Package$", r"Board|Total|Power|Package", r"."])
        gpu["vram_used_mb"] = pick(sensors, "gpu", "SmallData", [r"Memory Used", r"Dedicated Memory Used"])
        gpu["vram_total_mb"] = pick(sensors, "gpu", "SmallData", [r"Memory Total"])
        gpu["fan_pct"] = pick(sensors, "gpu", "Controls", [r"Fan"])

    ctrl = {s["name"]: s["value"] for s in sensors if s["group"] == "Controls"}
    fans = []
    for s in sensors:
        if s["group"] == "Fans" and s["value"] is not None and s["value"] > 0:
            fans.append({"name": s["name"], "rpm": s["value"], "pct": ctrl.get(s["name"]),
                         "max_rpm": s["max"], "where": s["cls"]})
    if fans:
        snap["fans"] = fans

    bt = [{"name": s["name"], "temp": s["value"]} for s in sensors
          if s["cls"] == "board" and s["group"] == "Temperatures" and s["value"] and 0 < s["value"] < 125]
    bv = [{"name": s["name"], "value": s["value"], "nominal": nominal_v(s["name"])} for s in sensors
          if s["cls"] == "board" and s["group"] == "Voltages" and s["value"] is not None]
    snap["board"]["name"] = next((s["hw"] for s in sensors if s["cls"] == "board"), snap["board"].get("name"))
    if bt:
        snap["board"]["temps"] = bt
    if bv:
        snap["board"]["volts"] = bv

    dimm = [{"name": (s["hw"] or "DIMM") + (" " + s["name"] if s["name"] not in ("Temperature",) else ""),
             "temp": s["value"]} for s in sensors if s["cls"] == "ram" and s["group"] == "Temperatures"]
    if dimm:
        snap["ram"]["dimms"] = dimm

    disks = {}
    for s in sensors:
        if s["cls"] == "disk":
            d = disks.setdefault(s["hw"], {"name": s["hw"]})
            if s["group"] == "Temperatures" and "temp" not in d:
                d["temp"] = s["value"]
            if s["group"] == "Levels" and re.search(r"Remaining Life|Available Spare", s["name"]) and "life" not in d:
                d["life"] = s["value"]
            if s["group"] == "Levels" and re.search(r"Percentage Used", s["name"]):
                d["life"] = 100 - s["value"]
    if disks:
        snap["smart"] = list(disks.values())

    psu = [s for s in sensors if s["cls"] == "psu"]
    if psu:
        snap["psu"]["name"] = psu[0]["hw"]
        snap["psu"]["temp"] = next((s["value"] for s in psu if s["group"] == "Temperatures"), None)
        snap["psu"]["power_w"] = next((s["value"] for s in psu if s["group"] == "Powers" and re.search("total|output|power", s["name"], re.I)), None)
        snap["psu"]["efficiency"] = next((s["value"] for s in psu if re.search("efficien", s["name"], re.I)), None)
        snap["psu"]["fan_rpm"] = next((s["value"] for s in psu if s["group"] == "Fans"), None)


def nominal_v(name):
    n = name.lower().replace(" ", "")
    for key, v in (("+12v", 12.0), ("12v", 12.0), ("+5v", 5.0), ("5vsb", 5.0), ("+3.3v", 3.3), ("3vcc", 3.3),
                   ("+3v", 3.3), ("avcc", 3.3), ("3vsb", 3.3)):
        if key in n:
            return v
    return None


# ---------------------------------------------------------------- other sources
def from_nvidia_smi(snap):
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,temperature.gpu,utilization.gpu,clocks.gr,power.draw,"
                              "memory.used,memory.total,fan.speed", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=3, creationflags=NOWIN).stdout.strip()
    except Exception:
        return False
    if not out:
        return False
    p = [x.strip() for x in out.splitlines()[0].split(",")]
    g = snap["gpu"]
    g.update({"name": p[0], "temp": fnum(p[1]), "load": fnum(p[2]), "clock_mhz": fnum(p[3]),
              "power_w": fnum(p[4]), "vram_used_mb": fnum(p[5]), "vram_total_mb": fnum(p[6]), "fan_pct": fnum(p[7])})
    return True


CPU_NAME = None


def cpu_name():
    global CPU_NAME
    if CPU_NAME is None:
        CPU_NAME = ""
        try:
            if IS_WIN:
                import winreg
                k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
                CPU_NAME = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
            elif os.path.exists("/proc/cpuinfo"):
                m = re.search(r"model name\s*:\s*(.+)", open("/proc/cpuinfo").read())
                CPU_NAME = m.group(1).strip() if m else ""
        except Exception:
            pass
    return CPU_NAME or None


def from_psutil(snap, full_temps):
    if not psutil:
        return
    c = snap["cpu"]
    if not c.get("name"):
        c["name"] = cpu_name()
    tot = psutil.cpu_percent()
    if c.get("load") is None:
        c["load"] = tot
    per = psutil.cpu_percent(percpu=True)
    fr = psutil.cpu_freq()
    if c.get("clock_mhz") is None:
        c["clock_mhz"] = fr.current if fr else None
    c["threads"] = psutil.cpu_count()
    c.setdefault("cores", [{"name": f"Core #{i + 1}", "temp": None, "load": v, "clock": None} for i, v in enumerate(per)])
    vm = psutil.virtual_memory()
    sw = psutil.swap_memory()
    snap["ram"].update({"used_gb": vm.used / 2**30, "total_gb": vm.total / 2**30, "pct": vm.percent, "swap_pct": sw.percent})
    disks = []
    for p in psutil.disk_partitions(all=False):
        if "cdrom" in p.opts or not p.fstype:
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except Exception:
            continue
        if u.total < 2**30 or any(d["total_gb"] == round(u.total / 2**30, 1) and d["used_pct"] == u.percent for d in disks):
            continue
        disks.append({"name": p.mountpoint, "used_pct": u.percent, "total_gb": round(u.total / 2**30, 1),
                      "free_gb": round(u.free / 2**30, 1)})
    snap["disks"] = disks[:8]
    if full_temps and hasattr(psutil, "sensors_temperatures"):
        try:
            t = psutil.sensors_temperatures() or {}
        except Exception:
            t = {}
        for key in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal"):
            if key in t:
                ent = t[key]
                pkg = next((e.current for e in ent if re.search(r"Package|Tctl|Tdie", e.label or "")), ent[0].current)
                c["temp"] = pkg
                cores = [e for e in ent if re.match(r"Core \d+", e.label or "")]
                if cores:
                    c["cores"] = [{"name": e.label, "temp": e.current, "load": per[i] if i < len(per) else None,
                                   "clock": None} for i, e in enumerate(cores)]
                break
        if "amdgpu" in t and snap["gpu"].get("temp") is None:
            snap["gpu"]["temp"] = t["amdgpu"][0].current
            snap["gpu"]["name"] = snap["gpu"].get("name") or "AMD GPU"
        for key in ("nvme", "drivetemp"):
            if key in t:
                snap["smart"] = [{"name": f"{key} {i}", "temp": e.current} for i, e in enumerate(t[key][:4])]
        bt = [{"name": f"{k} {e.label}".strip(), "temp": e.current} for k in ("acpitz", "nct6775", "it87", "pch_cannonlake")
              for e in t.get(k, [])]
        if bt:
            snap["board"]["temps"] = bt[:8]
        if hasattr(psutil, "sensors_fans"):
            try:
                f = psutil.sensors_fans() or {}
                fans = [{"name": e.label or k, "rpm": e.current, "pct": None} for k, v in f.items() for e in v if e.current]
                if fans:
                    snap["fans"] = fans
            except Exception:
                pass


# ---------------------------------------------------------------- network
class Net:
    def __init__(self):
        self.pings = deque(maxlen=40)  # (ts, ms or None)
        self.last_io = None
        self.down = self.up = 0.0
        self.speedtest = None
        self.speedtest_running = False
        self.target = CFG["network"]["ping_targets"][0]
        threading.Thread(target=self._ping_loop, daemon=True).start()

    def _ping_once(self, host):
        cmd = ["ping", "-n", "1", "-w", "1000", host] if IS_WIN else ["ping", "-c", "1", "-W", "1", host]
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=3, creationflags=NOWIN).stdout
        except Exception:
            return None
        m = re.search(r"time[=<]\s*([\d.,]+)\s*ms", out, re.I)
        if m:
            return fnum(m.group(1))
        return None

    def _ping_loop(self):
        while True:
            ms = self._ping_once(self.target)
            if ms is None and len(CFG["network"]["ping_targets"]) > 1:
                ms = self._ping_once(CFG["network"]["ping_targets"][1])
            self.pings.append((time.time(), ms))
            time.sleep(CFG["network"]["ping_seconds"])

    def sample(self):
        if psutil:
            io = psutil.net_io_counters()
            now = time.time()
            if self.last_io:
                dt = max(0.1, now - self.last_io[0])
                self.down = (io.bytes_recv - self.last_io[1]) * 8 / dt / 1e6
                self.up = (io.bytes_sent - self.last_io[2]) * 8 / dt / 1e6
            self.last_io = (now, io.bytes_recv, io.bytes_sent)
        vals = [p[1] for p in self.pings]
        ok = [v for v in vals if v is not None]
        jitter = avg([abs(a - b) for a, b in zip(ok, ok[1:])]) if len(ok) > 2 else None
        return {"ping_ms": ok[-1] if ok else None, "ping_avg": avg(ok[-10:]), "jitter_ms": jitter,
                "loss_pct": (100 * (len(vals) - len(ok)) / len(vals)) if vals else None,
                "down_mbps": round(self.down, 2), "up_mbps": round(self.up, 2), "target": self.target,
                "speedtest": self.speedtest, "speedtest_running": self.speedtest_running}

    def run_speedtest(self):
        if self.speedtest_running:
            return
        self.speedtest_running = True

        def go():
            res = {"ts": time.time()}
            try:
                t0 = time.time()
                n = 0
                with urllib.request.urlopen("https://speed.cloudflare.com/__down?bytes=50000000", timeout=30) as r:
                    while True:
                        b = r.read(1 << 16)
                        if not b or time.time() - t0 > 12:
                            n += len(b)
                            break
                        n += len(b)
                res["down"] = round(n * 8 / (time.time() - t0) / 1e6, 1)
                data = os.urandom(15_000_000)
                t0 = time.time()
                req = urllib.request.Request("https://speed.cloudflare.com/__up", data=data, method="POST",
                                             headers={"Content-Type": "application/octet-stream"})
                urllib.request.urlopen(req, timeout=40).read()
                res["up"] = round(len(data) * 8 / (time.time() - t0) / 1e6, 1)
            except Exception as e:
                res["error"] = str(e)[:120]
            self.speedtest = res
            self.speedtest_running = False

        threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------- gaming detection
class GameWatch:
    def __init__(self):
        self.names = set(n.lower() for n in CFG["gaming"]["processes"])
        self.last_scan = 0
        self.found = None
        self.heavy_since = None
        self.active = None  # {"game","start", samples...}

    def scan(self):
        if not psutil or time.time() - self.last_scan < 10:
            return self.found
        self.last_scan = time.time()
        self.found = None
        try:
            for p in psutil.process_iter(["name"]):
                n = (p.info.get("name") or "").lower()
                if n in self.names:
                    self.found = re.sub(r"(-win64-shipping|_dx12|_dx11)?\.exe$", "", p.info["name"], flags=re.I)
                    break
        except Exception:
            pass
        return self.found


# ---------------------------------------------------------------- demo simulator
class Demo:
    """A believable gaming PC: idles, then plays a game every few minutes."""

    def __init__(self):
        self.t0 = time.time()
        self.cpu_t, self.gpu_t = 42.0, 38.0

    def phase(self, t=None):
        t = (t or time.time()) - self.t0
        cyc = t % 300
        return ("gaming", "Cyberpunk2077") if 90 < cyc < 270 else ("idle", None)

    def snapshot(self, snap):
        ph, game = self.phase()
        g = ph == "gaming"
        n = lambda s: random.gauss(0, s)
        cpu_load = max(1, (46 if g else 6) + n(6 if g else 2))
        gpu_load = max(0, (97 if g else 3) + n(2 if g else 1.5))
        self.cpu_t += ((74 if g else 43) - self.cpu_t) * 0.08 + n(0.6)
        self.gpu_t += ((71 if g else 39) - self.gpu_t) * 0.06 + n(0.4)
        cores = []
        for i in range(8):
            ld = max(0, min(100, cpu_load + n(18) + (25 if g and i in (0, 3) else 0)))
            cores.append({"name": f"Core #{i + 1}", "temp": round(self.cpu_t - 4 + ld * 0.06 + n(1), 1),
                          "load": round(ld, 1), "clock": round((4850 if g else 3600) + n(120))})
        snap["cpu"].update({"name": "AMD Ryzen 7 7800X3D (simulated)", "temp": round(self.cpu_t, 1),
                            "load": round(cpu_load, 1), "clock_mhz": avg([c["clock"] for c in cores]),
                            "power_w": round((78 if g else 28) + n(4), 1), "cores": cores, "voltage": 1.18 + n(0.02),
                            "threads": 16})
        snap["gpu"].update({"name": "NVIDIA GeForce RTX 4070 Ti SUPER (simulated)", "temp": round(self.gpu_t, 1),
                            "hotspot": round(self.gpu_t + (12 if g else 7) + n(0.6), 1),
                            "mem_temp": round(self.gpu_t + (8 if g else 4) + n(0.5), 1), "load": round(min(100, gpu_load), 1),
                            "clock_mhz": round((2745 if g else 210) + n(25)), "mem_clock_mhz": 10501 if g else 405,
                            "power_w": round((262 if g else 14) + n(9 if g else 1), 1),
                            "vram_used_mb": round((10800 if g else 1500) + n(150)), "vram_total_mb": 16376,
                            "fan_pct": round(max(0, (62 if g else 0) + n(2)))})
        cf = 0.35 + (self.cpu_t - 40) / 60
        snap["fans"] = [
            {"name": "CPU Fan", "rpm": round(600 + cf * 1300 + n(15)), "max_rpm": 2000, "where": "board"},
            {"name": "Pump", "rpm": round(2600 + n(20)), "max_rpm": 3000, "where": "board"},
            {"name": "Front Intake 1", "rpm": round(650 + cf * 700 + n(10)), "max_rpm": 1600, "where": "board"},
            {"name": "Front Intake 2", "rpm": round(648 + cf * 700 + n(10)), "max_rpm": 1600, "where": "board"},
            {"name": "Rear Exhaust", "rpm": round(700 + cf * 650 + n(10)), "max_rpm": 1600, "where": "board"},
            {"name": "GPU Fan 1", "rpm": round(snap["gpu"]["fan_pct"] * 31 + n(10)) if g else 0, "max_rpm": 3100, "where": "gpu"},
            {"name": "GPU Fan 2", "rpm": round(snap["gpu"]["fan_pct"] * 31 + n(10)) if g else 0, "max_rpm": 3100, "where": "gpu"},
        ]
        snap["board"].update({"name": "ASUS ROG STRIX B650E-F (simulated)", "temps": [
            {"name": "Motherboard", "temp": round(33 + (5 if g else 0) + n(0.3), 1)},
            {"name": "Chipset", "temp": round(49 + (3 if g else 0) + n(0.3), 1)},
            {"name": "VRM MOS", "temp": round(41 + (14 if g else 0) + n(0.4), 1)},
            {"name": "System 2", "temp": round(30 + (3 if g else 0) + n(0.3), 1)}],
            "volts": [{"name": "+12V", "value": round(12.1 - (0.08 if g else 0) + n(0.01), 3), "nominal": 12.0},
                      {"name": "+5V", "value": round(5.04 + n(0.005), 3), "nominal": 5.0},
                      {"name": "+3.3V", "value": round(3.34 + n(0.004), 3), "nominal": 3.3},
                      {"name": "CPU VCore", "value": round(1.18 + n(0.02), 3), "nominal": None},
                      {"name": "DRAM", "value": round(1.35 + n(0.003), 3), "nominal": None}]})
        used = (21.4 if g else 11.2) + n(0.2)
        snap["ram"].update({"used_gb": used, "total_gb": 32, "pct": used / 32 * 100, "swap_pct": 3.0, "speed_mhz": 6000,
                            "dimms": [{"name": "DIMM A2", "temp": round(39 + (6 if g else 0) + n(0.3), 1)},
                                      {"name": "DIMM B2", "temp": round(40 + (6 if g else 0) + n(0.3), 1)}]})
        snap["disks"] = [{"name": "C:\\", "used_pct": 61.0, "total_gb": 1863.0, "free_gb": 726.6},
                         {"name": "D:\\", "used_pct": 78.4, "total_gb": 3726.0, "free_gb": 804.8}]
        snap["smart"] = [{"name": "Samsung 990 PRO 2TB", "temp": round(44 + (6 if g else 0) + n(0.4), 1), "life": 97},
                         {"name": "WD Black SN850X 4TB", "temp": round(41 + (3 if g else 0) + n(0.4), 1), "life": 99}]
        snap["psu"].update({"name": "Corsair RM850x (simulated)", "temp": round(36 + (9 if g else 0) + n(0.3), 1),
                            "power_w": round((418 if g else 96) + n(8)), "efficiency": 91.4 if g else 86.0,
                            "fan_rpm": 620 if g else 0})
        pg = 18 if g else 14
        snap["net"] = {"ping_ms": round(max(5, pg + n(3)), 1), "ping_avg": pg, "jitter_ms": round(abs(n(1.5)) + 1, 1),
                       "loss_pct": 0.0, "down_mbps": round(max(0, (2.4 if g else 0.4) + n(0.4)), 2),
                       "up_mbps": round(max(0, (0.6 if g else 0.1) + n(0.1)), 2), "target": "1.1.1.1",
                       "speedtest": {"ts": time.time() - 3600, "down": 942.3, "up": 41.8}, "speedtest_running": False}
        return game


def seed_demo_week(db):
    if db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] > 100:
        return
    rows, sessions = [], []
    now = time.time()
    start = now - 14 * 86400
    t = start
    rnd = random.Random(7)
    plan = {}
    for d in range(15):
        day0 = datetime.fromtimestamp(start).replace(hour=0, minute=0, second=0) + timedelta(days=d)
        if rnd.random() < 0.85:
            h = rnd.choice([17, 18, 19, 20, 21])
            s = day0.timestamp() + h * 3600 + rnd.randint(0, 1800)
            plan[d] = (s, s + rnd.randint(45, 200) * 60, rnd.choice(["Cyberpunk2077", "cs2", "Fortnite", "Valorant"]))
    while t < now:
        d = int((t - start) // 86400)
        hr = datetime.fromtimestamp(t).hour
        on = 9 <= hr <= 23
        g = d in plan and plan[d][0] <= t <= plan[d][1]
        aging = (t - start) / 86400 * 0.12  # slow dust build-up for the trend line
        cpu = (73 if g else 44 if on else 38) + aging + rnd.gauss(0, 2)
        gpu = (70 if g else 40 if on else 34) + aging + rnd.gauss(0, 1.5)
        rows.append((t, cpu, gpu, 48 if g else 7, 97 if g else 3, 80 if g else 28, 260 if g else 14,
                     60 if g else 35, 36 if g else 32, 17 + rnd.gauss(0, 3), 2 if g else 0.3, 0.5,
                     1 if g else 0, plan[d][2] if g else None, 1.0 if on or g else 0))
        t += 300
    db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    for s, e, game in plan.values():
        if e < now:
            db.execute("INSERT INTO sessions (start,end,game,cpu_avg,cpu_max,gpu_avg,gpu_max,hot_avg,cpu_load,gpu_load,ping_avg,power_avg) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       (s, e, game, 73 + rnd.gauss(0, 1), 81 + rnd.gauss(0, 2), 70, 76 + rnd.gauss(0, 2), 83, 48, 97,
                        18, 340))
    db.commit()


# ---------------------------------------------------------------- storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (ts REAL, cpu_temp REAL, gpu_temp REAL, cpu_load REAL, gpu_load REAL,
  cpu_power REAL, gpu_power REAL, ram_pct REAL, board_temp REAL, ping REAL, down REAL, up REAL,
  gaming INTEGER, game TEXT, n REAL);
CREATE INDEX IF NOT EXISTS ix_samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS sessions (id INTEGER PRIMARY KEY, start REAL, end REAL, game TEXT,
  cpu_avg REAL, cpu_max REAL, gpu_avg REAL, gpu_max REAL, hot_avg REAL, cpu_load REAL, gpu_load REAL,
  ping_avg REAL, power_avg REAL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS events (ts REAL, level TEXT, msg TEXT);
"""


class Store:
    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)

    def q(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def x(self, sql, args=()):
        with self.lock:
            c = self.db.execute(sql, args)
            self.db.commit()
            return c.lastrowid

    def meta(self, k, v=None):
        if v is None:
            r = self.q("SELECT v FROM meta WHERE k=?", (k,))
            return r[0][0] if r else None
        self.x("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(v)))


# ---------------------------------------------------------------- monitor
class Monitor:
    def __init__(self, demo=False):
        self.demo = Demo() if demo else None
        self.store = Store(os.path.join(HERE, "demo.db" if demo else "pchealth.db"))
        if demo:
            seed_demo_week(self.store.db)
        self.net = None if demo else Net()
        self.games = GameWatch()
        self.ring = deque(maxlen=1800)  # 60 min at 2 s
        self.now = {}
        self.sensors = []
        self.source = "demo" if demo else "starting"
        self.boot = psutil.boot_time() if psutil else time.time()
        self.pending = []
        self.session = None
        self.alert_state = {}
        self.wmi_ts = 0
        self.wmi_cache = []
        if psutil:
            psutil.cpu_percent(percpu=True)

    def empty(self):
        return {"cpu": {"tjmax": CFG["pc"]["cpu_tjmax"]}, "gpu": {}, "fans": [], "ram": {}, "board": {"temps": [], "volts": []},
                "psu": {"rated_w": CFG["pc"]["psu_rated_watts"]}, "disks": [], "smart": [], "net": {}}

    def collect(self):
        snap = self.empty()
        game = None
        if self.demo:
            game = self.demo.snapshot(snap)
            self.sensors = []
        else:
            srcs = []
            try:
                self.sensors = read_lhm()
                from_lhm(self.sensors, snap)
                srcs.append("LibreHardwareMonitor")
            except Exception:
                self.sensors = []
                if IS_WIN and time.time() - self.wmi_ts > 4:  # backup: WMI (slower, so not every tick)
                    self.wmi_ts = time.time()
                    try:
                        self.wmi_cache = read_lhm_wmi()
                    except Exception:
                        self.wmi_cache = []
                if self.wmi_cache:
                    self.sensors = self.wmi_cache
                    from_lhm(self.sensors, snap)
                    srcs.append("LibreHardwareMonitor (WMI)")
            from_psutil(snap, full_temps=not self.sensors)
            if snap["gpu"].get("temp") is None and from_nvidia_smi(snap):
                srcs.append("nvidia-smi")
            srcs.append("psutil")
            self.source = " + ".join(srcs)
            snap["net"] = self.net.sample()
            game = self.games.scan()
        c, g = snap["cpu"], snap["gpu"]
        snap["psu"]["est_power_w"] = round((c.get("power_w") or 0) + (g.get("power_w") or 0) + CFG["pc"]["base_system_watts"])
        snap["ts"] = time.time()
        snap["host"] = socket.gethostname() if not self.demo else "GAMING-RIG (demo)"
        snap["os"] = f"{platform.system()} {platform.release()}"
        snap["uptime_s"] = time.time() - self.boot if not self.demo else 3 * 3600 + (time.time() - self.demo.t0)
        snap["source"] = self.source
        snap["cpu_level"] = temp_level("cpu", c.get("temp"), c.get("load"))
        snap["gpu_level"] = temp_level("gpu", g.get("temp"), g.get("load"))
        snap["cpu_state"], snap["gpu_state"] = load_state(c.get("load")), load_state(g.get("load"))
        self.track_gaming(snap, game)
        snap["insights"] = self.insights(snap)
        snap["score"], snap["score_reasons"] = health_score(snap)
        self.now = snap
        self.ring.append(slim(snap))
        self.pending.append(slim(snap))

    def track_gaming(self, snap, game):
        gl = snap["gpu"].get("load") or 0
        gw = self.games
        if gl >= CFG["gaming"]["gpu_load_trigger"]:
            gw.heavy_since = gw.heavy_since or time.time()
        else:
            gw.heavy_since = None
        heavy = gw.heavy_since and time.time() - gw.heavy_since >= CFG["gaming"]["trigger_seconds"]
        playing = game or ("Heavy GPU load" if heavy else None)
        if self.demo:
            playing = game
        s = self.session
        if playing and not s:
            s = self.session = {"game": playing, "start": time.time(), "cpu": [], "gpu": [], "hot": [], "cl": [], "gl": [],
                                "ping": [], "pw": [], "idle_since": None}
            self.event("info", f"Gaming session started: {playing}")
        if s:
            if playing and s["game"] == "Heavy GPU load" and game:
                s["game"] = game
            s["cpu"].append(snap["cpu"].get("temp"))
            s["gpu"].append(snap["gpu"].get("temp"))
            s["hot"].append(snap["gpu"].get("hotspot"))
            s["cl"].append(snap["cpu"].get("load"))
            s["gl"].append(gl)
            s["ping"].append(snap["net"].get("ping_ms"))
            s["pw"].append(snap["psu"].get("power_w") or snap["psu"]["est_power_w"])
            if not playing:
                s["idle_since"] = s["idle_since"] or time.time()
                if time.time() - s["idle_since"] > 45:
                    self.end_session()
            else:
                s["idle_since"] = None
        s = self.session
        snap["gaming"] = {"active": bool(s), "game": s["game"] if s else None, "since": s["start"] if s else None,
                          "cpu_max": max([x for x in s["cpu"] if x] or [None]) if s else None,
                          "gpu_max": max([x for x in s["gpu"] if x] or [None]) if s else None,
                          "cpu_avg": avg(s["cpu"]) if s else None, "gpu_avg": avg(s["gpu"]) if s else None}

    def end_session(self):
        s, self.session = self.session, None
        if not s or time.time() - s["start"] < 120:
            return
        mx = lambda xs: max([x for x in xs if x is not None] or [0])
        self.store.x("INSERT INTO sessions (start,end,game,cpu_avg,cpu_max,gpu_avg,gpu_max,hot_avg,cpu_load,gpu_load,ping_avg,power_avg) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (s["start"], time.time(), s["game"], avg(s["cpu"]), mx(s["cpu"]), avg(s["gpu"]), mx(s["gpu"]),
                      avg(s["hot"]), avg(s["cl"]), avg(s["gl"]), avg(s["ping"]), avg(s["pw"])))
        self.event("info", f"Gaming session ended: {s['game']} ({(time.time() - s['start']) / 60:.0f} min)")

    def event(self, level, msg):
        self.store.x("INSERT INTO events VALUES (?,?,?)", (time.time(), level, msg))

    def insights(self, snap):
        out = []
        c, g = snap["cpu"], snap["gpu"]
        lvl = {0: "ok", 1: "ok", 2: "warn", 3: "bad"}
        if c.get("temp") is not None:
            head = c["tjmax"] - c["temp"]
            out.append({"k": "CPU thermal headroom", "v": f"{head:.0f}°C before throttling",
                        "lvl": "bad" if head < 5 else "warn" if head < 12 else "ok"})
        if g.get("hotspot") and g.get("temp"):
            d = g["hotspot"] - g["temp"]
            out.append({"k": "GPU hotspot gap", "v": f"{d:.0f}°C" + (" - check paste / mounting" if d > 20 else " - healthy contact"),
                        "lvl": "bad" if d > 25 else "warn" if d > 20 else "ok"})
        if snap["gaming"]["active"]:
            gl, cores = g.get("load") or 0, [x.get("load") or 0 for x in c.get("cores", [])]
            if gl >= 92:
                out.append({"k": "Bottleneck", "v": "GPU-bound (normal - your GPU is fully used)", "lvl": "ok"})
            elif cores and max(cores) > 90:
                out.append({"k": "Bottleneck", "v": "CPU-bound - a CPU thread is maxed while GPU waits", "lvl": "warn"})
            else:
                out.append({"k": "Bottleneck", "v": "Neither maxed (FPS cap / V-Sync likely)", "lvl": "ok"})
        ld = snap["psu"].get("power_w") or snap["psu"]["est_power_w"]
        rated = snap["psu"]["rated_w"]
        pct = ld / rated * 100
        out.append({"k": "PSU load", "v": f"{pct:.0f}% of {rated} W" + (" (sweet spot)" if 30 <= pct <= 70 else ""),
                    "lvl": "bad" if pct > 90 else "warn" if pct > 80 else "ok"})
        bad_v = [v for v in snap["board"].get("volts", []) if v.get("nominal") and abs(v["value"] / v["nominal"] - 1) > 0.05]
        if snap["board"].get("volts"):
            out.append({"k": "Power rails", "v": "All within ATX ±5%" if not bad_v else
                        f"{bad_v[0]['name']} reads {bad_v[0]['value']:.2f} V (outside ±5%)", "lvl": "warn" if bad_v else "ok"})
        # alerts -> event log (once per state change)
        for key, level in (("cpu", snap["cpu_level"]), ("gpu", snap["gpu_level"])):
            prev = self.alert_state.get(key)
            if level is not None and level >= 2 and (prev is None or level > prev):
                self.event("warn" if level == 2 else "bad",
                           f"{key.upper()} {LEVELS[level]}: {snap[key]['temp']:.0f}°C at {snap[key + '_state']} load")
            self.alert_state[key] = level
        return out

    def flush(self):
        p, self.pending = self.pending, []
        if not p:
            return
        a = lambda k: avg([x.get(k) for x in p])
        gm = next((x["game"] for x in p if x.get("game")), None)
        self.store.x("INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (time.time(), a("cpu"), a("gpu"), a("cl"), a("gl"), a("cp"), a("gp"), a("ram"), a("board"),
                      a("ping"), a("down"), a("up"), 1 if gm else 0, gm, 1.0))

    def loop(self):
        last_flush = time.time()
        last_clean = 0
        while True:
            t = time.time()
            try:
                self.collect()
            except Exception as e:
                print("collect error:", e, file=sys.stderr)
            if t - last_flush >= 60:
                last_flush = t
                try:
                    self.flush()
                    self.maybe_report()
                except Exception as e:
                    print("flush error:", e, file=sys.stderr)
            if t - last_clean > 86400:
                last_clean = t
                cut = t - CFG["retention_days"] * 86400
                self.store.x("DELETE FROM samples WHERE ts<?", (cut,))
                self.store.x("DELETE FROM events WHERE ts<?", (cut,))
            time.sleep(max(0.2, CFG["sample_seconds"] - (time.time() - t)))

    def maybe_report(self):
        wr = CFG["weekly_report"]
        if not wr.get("enabled") or self.demo:
            return
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        now = datetime.now()
        if days[now.weekday()] != wr["day"].lower() or now.hour < wr["hour"]:
            return
        last = float(self.store.meta("last_report") or 0)
        if time.time() - last < 6 * 86400:
            return
        self.store.meta("last_report", time.time())
        path, sent = make_report(self.store)
        self.event("info", f"Weekly report saved{' and emailed' if sent else ''}: {os.path.basename(path)}")


def slim(s):
    temps = [t["temp"] for t in s["board"].get("temps", []) if t.get("temp")]
    return {"ts": s["ts"], "cpu": s["cpu"].get("temp"), "gpu": s["gpu"].get("temp"), "hot": s["gpu"].get("hotspot"),
            "cl": s["cpu"].get("load"), "gl": s["gpu"].get("load"), "cp": s["cpu"].get("power_w"),
            "gp": s["gpu"].get("power_w"), "ram": s["ram"].get("pct"), "board": avg(temps[:2]),
            "ping": s["net"].get("ping_ms"), "down": s["net"].get("down_mbps"), "up": s["net"].get("up_mbps"),
            "game": s["gaming"]["game"]}


def health_score(s):
    score, why = 100, []
    pen = [0, 3, 15, 35]
    for k in ("cpu", "gpu"):
        lv = s[k + "_level"]
        if lv:
            score -= pen[lv]
            why.append(f"{k.upper()} temperature is {LEVELS[lv]} for {s[k + '_state']} load (-{pen[lv]})")
    for f in s["fans"]:
        if f.get("where") == "board" and re.search("cpu|pump", f["name"], re.I) and not f.get("rpm"):
            score -= 25
            why.append(f"{f['name']} reads 0 RPM (-25)")
    for v in s["board"].get("volts", []):
        if v.get("nominal") and abs(v["value"] / v["nominal"] - 1) > 0.05:
            score -= 8
            why.append(f"{v['name']} outside ±5% (-8)")
            break
    if (s["ram"].get("pct") or 0) > 90:
        score -= 8
        why.append("RAM above 90% used (-8)")
    for d in s.get("disks", []):
        if d["used_pct"] > 92:
            score -= 4
            why.append(f"Drive {d['name']} almost full (-4)")
            break
    for d in s.get("smart", []):
        if (d.get("temp") or 0) > 70:
            score -= 8
            why.append(f"{d['name']} running hot (-8)")
        if d.get("life") is not None and d["life"] < 20:
            score -= 10
            why.append(f"{d['name']} life below 20% (-10)")
    p = s["psu"]
    if (p.get("power_w") or p["est_power_w"]) > 0.9 * p["rated_w"]:
        score -= 8
        why.append("PSU above 90% load (-8)")
    if (p.get("temp") or 0) > 60:
        score -= 6
        why.append("PSU temperature above 60°C (-6)")
    return max(0, score), why


# ---------------------------------------------------------------- weekly report
def week_data(store, days=7, end=None):
    end = end or time.time()
    start = end - days * 86400
    rows = store.q("SELECT ts,cpu_temp,gpu_temp,cpu_load,gpu_load,ping,gaming,n,cpu_power,gpu_power FROM samples "
                   "WHERE ts>=? AND ts<? ORDER BY ts", (start, end))
    daily, heat = {}, {}
    bands = {"cpu": [0, 0, 0, 0], "gpu": [0, 0, 0, 0]}
    for ts, ct, gt, cl, gl, ping, gaming, n, cp, gp in rows:
        dt = datetime.fromtimestamp(ts)
        d = daily.setdefault(dt.strftime("%Y-%m-%d"), {"cpu": [], "gpu": [], "ping": [], "game_min": 0, "on_min": 0})
        d["cpu"].append(ct)
        d["gpu"].append(gt)
        d["ping"].append(ping)
        mins = 5 if store_is_demo(store) else 1
        d["game_min"] += mins if gaming else 0
        d["on_min"] += mins
        h = heat.setdefault((dt.weekday(), dt.hour), [])
        h.append(ct)
        for k, t, l in (("cpu", ct, cl), ("gpu", gt, gl)):
            lv = temp_level(k, t, l)
            if lv is not None:
                bands[k][lv] += mins
    out_days = []
    for k in sorted(daily):
        d = daily[k]
        c = [x for x in d["cpu"] if x is not None]
        g = [x for x in d["gpu"] if x is not None]
        out_days.append({"date": k, "cpu_avg": avg(c), "cpu_max": max(c) if c else None, "gpu_avg": avg(g),
                         "gpu_max": max(g) if g else None, "ping_avg": avg(d["ping"]), "game_min": d["game_min"],
                         "on_min": d["on_min"]})
    sess = store.q("SELECT start,end,game,cpu_avg,cpu_max,gpu_avg,gpu_max,hot_avg,cpu_load,gpu_load,ping_avg,power_avg "
                   "FROM sessions WHERE start>=? AND start<? ORDER BY start DESC", (start, end))
    sessions = [dict(zip(["start", "end", "game", "cpu_avg", "cpu_max", "gpu_avg", "gpu_max", "hot_avg", "cpu_load",
                          "gpu_load", "ping_avg", "power_avg"], r)) for r in sess]
    gl = store.q("SELECT AVG(cpu_temp),AVG(gpu_temp) FROM samples WHERE ts>=? AND ts<? AND gaming=1", (start, end))[0]
    il = store.q("SELECT AVG(cpu_temp),AVG(gpu_temp) FROM samples WHERE ts>=? AND ts<? AND gaming=0 AND cpu_load<20", (start, end))[0]
    return {"days": out_days, "heat": [[k[0], k[1], avg(v)] for k, v in heat.items()], "bands": bands,
            "sessions": sessions, "gaming_avg": {"cpu": gl[0], "gpu": gl[1]}, "idle_avg": {"cpu": il[0], "gpu": il[1]},
            "start": start, "end": end}


def store_is_demo(store):
    return store.meta("demo") == "1"


def svg_bars(days, key_a, key_b, h=140, w=560):
    if not days:
        return ""
    vals = [d[key_b] or 0 for d in days] + [d[key_a] or 0 for d in days]
    top = max(100, max(vals))
    bw = w / len(days)
    s = [f'<svg width="{w}" height="{h + 26}" viewBox="0 0 {w} {h + 26}" xmlns="http://www.w3.org/2000/svg" font-family="Segoe UI,Arial" font-size="11">']
    for gl in (25, 50, 75, 100):
        y = h - gl / top * h
        s.append(f'<line x1="0" x2="{w}" y1="{y:.0f}" y2="{y:.0f}" stroke="#2c3442"/><text x="2" y="{y - 3:.0f}" fill="#7d8796">{gl}°</text>')
    for i, d in enumerate(days):
        x = i * bw
        for j, (k, col) in enumerate(((key_a, "#338ced"), (key_b, "#e76624"))):
            v = d[k] or 0
            bh = v / top * h
            s.append(f'<rect x="{x + bw * 0.2 + j * bw * 0.31:.0f}" y="{h - bh:.0f}" width="{bw * 0.28:.0f}" height="{bh:.0f}" rx="3" fill="{col}"/>')
        s.append(f'<text x="{x + bw / 2:.0f}" y="{h + 16}" fill="#a9b2c0" text-anchor="middle">{datetime.strptime(d["date"], "%Y-%m-%d").strftime("%a %d")}</text>')
    s.append("</svg>")
    return "".join(s)


def make_report(store, email=True):
    w = week_data(store)
    prev = week_data(store, end=w["start"])
    f1 = lambda v, u="°C": "–" if v is None else f"{v:.0f}{u}"
    game_h = sum(d["game_min"] for d in w["days"]) / 60
    hottest = max(w["sessions"], key=lambda s: s["gpu_max"] or 0, default=None)
    trend = ""
    if w["gaming_avg"]["cpu"] and prev["gaming_avg"]["cpu"]:
        dc = w["gaming_avg"]["cpu"] - prev["gaming_avg"]["cpu"]
        dg = (w["gaming_avg"]["gpu"] or 0) - (prev["gaming_avg"]["gpu"] or 0)
        hint = " Temps are creeping up at the same load - time to dust the filters and fans." if max(dc, dg) > 2 else ""
        trend = f"<p>While gaming vs last week: CPU {dc:+.1f}°C, GPU {dg:+.1f}°C.{hint}</p>"

    def pct(b):
        t = sum(b) or 1
        return " · ".join(f"{LEVELS[i]} {100 * b[i] / t:.0f}%" for i in range(4))

    rows = "".join(f"<tr><td>{datetime.strptime(d['date'], '%Y-%m-%d').strftime('%a %b %d')}</td><td>{f1(d['cpu_avg'])}</td>"
                   f"<td>{f1(d['cpu_max'])}</td><td>{f1(d['gpu_avg'])}</td><td>{f1(d['gpu_max'])}</td>"
                   f"<td>{d['game_min'] / 60:.1f} h</td><td>{f1(d['ping_avg'], ' ms')}</td></tr>" for d in w["days"])
    srows = "".join(f"<tr><td>{datetime.fromtimestamp(s['start']).strftime('%a %H:%M')}</td><td>{s['game']}</td>"
                    f"<td>{(s['end'] - s['start']) / 60:.0f} min</td><td>{f1(s['cpu_avg'])} / {f1(s['cpu_max'])}</td>"
                    f"<td>{f1(s['gpu_avg'])} / {f1(s['gpu_max'])}</td><td>{f1(s['ping_avg'], ' ms')}</td></tr>"
                    for s in w["sessions"][:15])
    ev = store.q("SELECT ts,level,msg FROM events WHERE ts>=? AND level IN ('warn','bad') ORDER BY ts DESC LIMIT 12", (w["start"],))
    evh = "".join(f"<li>{datetime.fromtimestamp(t).strftime('%a %H:%M')} – {m}</li>" for t, l, m in ev) or "<li>No temperature warnings this week 🎉</li>"
    span = f"{datetime.fromtimestamp(w['start']).strftime('%b %d')} – {datetime.fromtimestamp(w['end']).strftime('%b %d, %Y')}"
    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>PC Health weekly report {span}</title></head>
<body style="margin:0;background:#0d1117;color:#e6edf3;font-family:Segoe UI,Arial,sans-serif">
<div style="max-width:640px;margin:0 auto;padding:28px">
<div style="font-size:12px;letter-spacing:.12em;color:#7d8796;text-transform:uppercase">PC Health · weekly report</div>
<h1 style="margin:6px 0 2px;font-size:26px">{socket.gethostname()}</h1><div style="color:#a9b2c0">{span}</div>
<table style="width:100%;margin:22px 0;border-collapse:separate;border-spacing:8px"><tr>
<td style="background:#161b22;border-radius:12px;padding:14px"><div style="color:#7d8796;font-size:12px">Gaming time</div><div style="font-size:24px;font-weight:700">{game_h:.1f} h</div><div style="color:#7d8796;font-size:12px">{len(w['sessions'])} sessions</div></td>
<td style="background:#161b22;border-radius:12px;padding:14px"><div style="color:#7d8796;font-size:12px">CPU gaming / idle avg</div><div style="font-size:24px;font-weight:700">{f1(w['gaming_avg']['cpu'])} / {f1(w['idle_avg']['cpu'])}</div></td>
<td style="background:#161b22;border-radius:12px;padding:14px"><div style="color:#7d8796;font-size:12px">GPU gaming / idle avg</div><div style="font-size:24px;font-weight:700">{f1(w['gaming_avg']['gpu'])} / {f1(w['idle_avg']['gpu'])}</div></td>
</tr></table>
<h3>Daily peak temperatures <span style="font-weight:400;color:#7d8796;font-size:13px">■ <span style="color:#338ced">CPU</span> ■ <span style="color:#e76624">GPU</span></span></h3>
{svg_bars(w['days'], 'cpu_max', 'gpu_max')}
<p style="color:#a9b2c0">Time in each zone — CPU: {pct(w['bands']['cpu'])}<br>GPU: {pct(w['bands']['gpu'])}</p>
{trend}
{f"<p>🔥 Hottest session: <b>{hottest['game']}</b> on {datetime.fromtimestamp(hottest['start']).strftime('%A')} — GPU peaked at {f1(hottest['gpu_max'])}, CPU at {f1(hottest['cpu_max'])}.</p>" if hottest else ""}
<h3>Day by day</h3>
<table style="width:100%;border-collapse:collapse;font-size:13px" cellpadding="6">
<tr style="color:#7d8796;text-align:left"><th>Day</th><th>CPU avg</th><th>CPU peak</th><th>GPU avg</th><th>GPU peak</th><th>Gaming</th><th>Ping</th></tr>{rows}</table>
<h3>Gaming sessions</h3>
<table style="width:100%;border-collapse:collapse;font-size:13px" cellpadding="6">
<tr style="color:#7d8796;text-align:left"><th>When</th><th>Game</th><th>Length</th><th>CPU avg/peak</th><th>GPU avg/peak</th><th>Ping</th></tr>{srows or '<tr><td colspan=6>No sessions</td></tr>'}</table>
<h3>Warnings</h3><ul>{evh}</ul>
<p style="color:#7d8796;font-size:12px;margin-top:28px">Generated {datetime.now().strftime('%Y-%m-%d %H:%M')} by pchealth.py</p>
</div></body></html>"""
    os.makedirs(os.path.join(HERE, "reports"), exist_ok=True)
    path = os.path.join(HERE, "reports", f"weekly-{datetime.now().strftime('%Y-%m-%d')}.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    sent = False
    em = CFG["weekly_report"].get("email", {})
    if email and em.get("enabled") and em.get("app_password"):
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = f"PC Health weekly report – {span}"
            msg["From"], msg["To"] = em["username"], em["to"]
            msg.attach(MIMEText(html, "html", "utf-8"))
            with smtplib.SMTP(em["smtp_host"], em["smtp_port"], timeout=30) as s:
                s.starttls()
                s.login(em["username"], em["app_password"])
                s.send_message(msg)
            sent = True
        except Exception as e:
            print("Email failed:", e, file=sys.stderr)
    return path, sent


# ---------------------------------------------------------------- web server
MON = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype="application/json", code=200):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, default=lambda o: None).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        p = u.path
        if p in ("/", "/index.html"):
            with open(os.path.join(HERE, "dashboard.html"), "rb") as f:
                return self.send(f.read(), "text/html; charset=utf-8")
        if p == "/api/now":
            return self.send(MON.now)
        if p == "/api/history":
            mins = float(qs.get("minutes", ["10"])[0])
            cut = time.time() - mins * 60
            return self.send([r for r in MON.ring if r["ts"] >= cut])
        if p == "/api/longhistory":
            hours = float(qs.get("hours", ["24"])[0])
            rows = MON.store.q("SELECT ts,cpu_temp,gpu_temp,cpu_load,gpu_load,ping,gaming FROM samples WHERE ts>=? ORDER BY ts",
                               (time.time() - hours * 3600,))
            return self.send([dict(zip(["ts", "cpu", "gpu", "cl", "gl", "ping", "gaming"], r)) for r in rows])
        if p == "/api/week":
            return self.send(week_data(MON.store))
        if p == "/api/events":
            rows = MON.store.q("SELECT ts,level,msg FROM events ORDER BY ts DESC LIMIT 40")
            return self.send([{"ts": a, "level": b, "msg": c} for a, b, c in rows])
        if p == "/api/config":
            return self.send({"thresholds": CFG["thresholds"], "pc": CFG["pc"], "demo": bool(MON.demo), "lhm": bool(MON.sensors),
                              "email": bool(CFG["weekly_report"]["email"].get("enabled")),
                              "report_day": CFG["weekly_report"]["day"], "report_hour": CFG["weekly_report"]["hour"]})
        if p == "/api/sensors":
            return self.send(MON.sensors)
        if p.startswith("/reports/"):
            fn = os.path.basename(p)
            fp = os.path.join(HERE, "reports", fn)
            if os.path.isfile(fp):
                with open(fp, "rb") as f:
                    return self.send(f.read(), "text/html; charset=utf-8")
        self.send({"error": "not found"}, code=404)

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        if p == "/api/speedtest" and MON.net:
            MON.net.run_speedtest()
            return self.send({"ok": True})
        if p == "/api/report":
            path, sent = make_report(MON.store)
            return self.send({"url": "/reports/" + os.path.basename(path), "emailed": sent})
        self.send({"error": "not found"}, code=404)


def main():
    global MON
    ap = argparse.ArgumentParser(description="PC Health Dashboard")
    ap.add_argument("--demo", action="store_true", help="simulate a gaming PC")
    ap.add_argument("--lan", action="store_true", help="listen on your local network (view from phone)")
    ap.add_argument("--report", action="store_true", help="generate the weekly report now and exit")
    ap.add_argument("--port", type=int, default=CFG["port"])
    a = ap.parse_args()
    if not psutil and not a.demo:
        print("psutil is missing. Run:  pip install -r requirements.txt")
        sys.exit(1)
    if a.report:
        st = Store(os.path.join(HERE, "demo.db" if a.demo else "pchealth.db"))
        if a.demo:
            seed_demo_week(st.db)
            st.meta("demo", 1)
        path, sent = make_report(st)
        print("Report:", path, "(emailed)" if sent else "")
        return
    MON = Monitor(demo=a.demo)
    if a.demo:
        MON.store.meta("demo", 1)
    threading.Thread(target=MON.loop, daemon=True).start()
    host = "0.0.0.0" if a.lan else "127.0.0.1"
    srv = ThreadingHTTPServer((host, a.port), Handler)
    print(f"\n  PC Health Dashboard running  →  http://localhost:{a.port}")
    if a.lan:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("1.1.1.1", 80))
            print(f"  On your phone (same Wi-Fi)   →  http://{s.getsockname()[0]}:{a.port}")
        except Exception:
            pass
    print("  Press Ctrl+C to stop.\n")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        if MON.session:
            MON.end_session()
        MON.flush()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        import traceback
        with open(os.path.join(HERE, "pchealth-crash.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + traceback.format_exc() + "\n")
        raise
