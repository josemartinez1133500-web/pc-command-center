#!/usr/bin/env python3
"""
PC Command Center - one app for PC Health, PC Shield and Game Boost.

Starts the three tools in the background (each in its own process, so one can never take the
others down), restarts any that stop, and serves the combined window on http://localhost:8790.
    python hub.py            # normal
    python hub.py --demo     # PC Health with simulated sensors (for testing on any computer)
"""
import argparse, atexit, json, os, platform, secrets, socket, subprocess, sys, threading, time
import urllib.request, urllib.parse, urllib.error
import updater, drivers, alerts, specs
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
IS_WIN = platform.system() == "Windows"
NOWIN = 0x08000000 if IS_WIN else 0
TOKEN = secrets.token_hex(16)        # used by the hub window
CHILD_TOKEN = secrets.token_hex(16)  # shared with the tools so quick actions on the Overview work
PORT = 8790
BOOT = secrets.token_hex(4)  # changes on every restart, so open windows know to reload
LOG_FILE = os.path.join(HERE, "hub.log")


def log(*a):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    if sys.stderr:
        print(line, file=sys.stderr)
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 256 * 1024:
            os.replace(LOG_FILE, LOG_FILE + ".old")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def cfg_port(folder, default):
    try:
        with open(os.path.join(HERE, folder, "config.json"), encoding="utf-8-sig") as f:
            return int(json.load(f).get("port", default))
    except Exception:
        return default


APPS = {
    "health": {"name": "PC Health", "dir": "health", "script": "pchealth.py", "port": cfg_port("health", 8777), "probe": "/api/config"},
    "shield": {"name": "PC Shield", "dir": "shield", "script": "pcshield.py", "port": 8780, "probe": "/api/state"},
    "boost": {"name": "Game Boost", "dir": "boost", "script": "gameboost.py", "port": cfg_port("boost", 8782), "probe": "/api/state"},
}
PROCS = {}
STARTS = {k: [] for k in APPS}
DEMO = False
STOPPING = False


def port_up(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def start(key):
    a = APPS[key]
    d = os.path.join(HERE, a["dir"])
    args = [sys.executable, os.path.join(d, a["script"])]
    if key == "health" and DEMO:
        args.append("--demo")
    env = dict(os.environ, PCHUB_TOKEN=CHILD_TOKEN, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    try:
        errf = open(os.path.join(d, "errors.log"), "w", encoding="utf-8")
        PROCS[key] = subprocess.Popen(args, cwd=d, env=env, creationflags=NOWIN,
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errf)
        errf.close()
        STARTS[key].append(time.time())
        log("started", a["name"], "pid", PROCS[key].pid)
    except Exception as e:
        log("could not start", a["name"], repr(e))


def last_error(key):
    """The end of a tool's error output, shown in the window if it won't start."""
    try:
        with open(os.path.join(HERE, APPS[key]["dir"], "errors.log"), encoding="utf-8", errors="replace") as f:
            lines = [l.rstrip() for l in f.read().splitlines() if l.strip()]
        tb = [i for i, l in enumerate(lines) if l.startswith("Traceback")]
        lines = lines[tb[-1]:] if tb else lines
        return "\n".join(lines[-12:])[-1500:] or None
    except Exception:
        return None


def stop_children():
    for p in PROCS.values():
        try:
            p.terminate()
        except Exception:
            pass


def supervise():
    """Keep the three tools running. A tool that keeps crashing is retried at most 5 times per 10 minutes."""
    first = True
    while True:
        for key, a in APPS.items():
            if STOPPING:
                break
            p = PROCS.get(key)
            alive = p is not None and p.poll() is None
            if alive:
                continue
            if port_up(a["port"]):
                continue  # already running (e.g. started by an older install) - use it
            recent = [t for t in STARTS[key] if time.time() - t < 600]
            if len(recent) >= 5:
                continue
            if p is not None:
                log(a["name"], "stopped with code", p.returncode, "- restarting.", last_error(key) or "")
            start(key)
        if first:
            first = False
        time.sleep(5)


def get_json(port, path, timeout=2.5):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Host": f"localhost:{port}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def post_json(port, path, body=None, timeout=5):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method="POST",
                                 headers={"Host": f"localhost:{port}", "Content-Type": "application/json",
                                          "X-Token": CHILD_TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


# ------------------------------------------------------------ summary for the Overview page
def health_summary():
    try:
        n = get_json(APPS["health"]["port"], "/api/now")
        c, g, net, ram = n.get("cpu") or {}, n.get("gpu") or {}, n.get("net") or {}, n.get("ram") or {}
        return {"score": n.get("score"), "reasons": n.get("score_reasons") or [], "host": n.get("host"),
                "source": n.get("source"), "uptime": n.get("uptime_s"),
                "cpu": {"name": c.get("name"), "temp": c.get("temp"), "load": c.get("load"),
                        "level": n.get("cpu_level"), "state": n.get("cpu_state")},
                "gpu": {"name": g.get("name"), "temp": g.get("temp"), "load": g.get("load"),
                        "level": n.get("gpu_level"), "state": n.get("gpu_state")},
                "ram": {"pct": ram.get("pct"), "used": ram.get("used_gb"), "total": ram.get("total_gb")},
                "net": {"ping": net.get("ping_ms"), "jitter": net.get("jitter_ms"), "loss": net.get("loss_pct"),
                        "down": net.get("down_mbps"), "up": net.get("up_mbps"), "speedtest": net.get("speedtest")},
                "disks": n.get("disks") or [], "gaming": n.get("gaming") or {}, "insights": n.get("insights") or []}
    except Exception as e:
        return {"error": str(e)}


def summary():
    out = {"ts": time.time(), "apps": {}}
    for key, a in APPS.items():
        up = port_up(a["port"])
        p = PROCS.get(key)
        crashed = not up and p is not None and p.poll() is not None
        out["apps"][key] = {"name": a["name"], "port": a["port"], "up": up, "crashed": crashed,
                            "starts": len([t for t in STARTS[key] if time.time() - t < 600]),
                            "error": last_error(key) if crashed else None}

    def health():
        out["health"] = health_summary()

    def shield():
        try:
            s = get_json(APPS["shield"]["port"], "/api/state")
            sec = s.get("security") or {}
            hist = s.get("history") or {}
            scans = hist.get("scans") or []
            cleanups = hist.get("cleanups") or []
            out["shield"] = {"score": sec.get("score"), "loading": sec.get("loading"),
                             "todo": [{"name": i["name"], "detail": i["detail"], "pts": i.get("pts", 0)}
                                      for i in (sec.get("items") or []) if not i.get("ok") and not i.get("info")],
                             "threats": s.get("active_threats", sum(1 for t in (s.get("threats") or []) if t.get("active"))),
                             "past_threats": len(s.get("threats") or []), "scan": s.get("scan") or {},
                             "last_scan": scans[-1] if scans else None, "last_clean": cleanups[-1] if cleanups else None,
                             "clean": {k: (s.get("clean") or {}).get(k) for k in ("phase", "progress", "freed")}}
        except Exception as e:
            out["shield"] = {"error": str(e)}

    def boost():
        try:
            b = get_json(APPS["boost"]["port"], "/api/state")
            B, L = b.get("boost") or {}, b.get("live") or {}
            out["boost"] = {"active": B.get("active"), "since": B.get("since"), "auto": B.get("auto"),
                            "game": (B.get("game") or L.get("game") or {}).get("name") if (B.get("game") or L.get("game")) else None,
                            "detected": bool(L.get("game")), "mem": L.get("mem") or {}, "cpu": L.get("cpu"),
                            "net": L.get("net") or {}, "settings": b.get("settings") or {},
                            "todo": [{"name": c["name"], "detail": c["d"], "impact": c.get("impact")}
                                     for c in (b.get("checks") or []) if not c.get("ok")]}
        except Exception as e:
            out["boost"] = {"error": str(e)}

    ts = [threading.Thread(target=f) for f in (health, shield, boost)]
    [t.start() for t in ts]
    [t.join(4) for t in ts]
    return out


ACTIONS = {
    "boost": ("boost", "/api/boost", None),
    "restore": ("boost", "/api/restore", None),
    "freeram": ("boost", "/api/freeram", None),
    "quickscan": ("shield", "/api/scan", {"kind": "quick"}),
    "speedtest": ("health", "/api/speedtest", None),
}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype="application/json", code=200):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body).encode()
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
            with open(os.path.join(HERE, "hub.html"), encoding="utf-8") as f:
                return self.send(f.read().replace("__HUB_TOKEN__", TOKEN).encode(), "text/html; charset=utf-8")
        if p == "/widget":
            with open(os.path.join(HERE, "widget.html"), encoding="utf-8") as f:
                return self.send(f.read().replace("__HUB_TOKEN__", TOKEN).encode(), "text/html; charset=utf-8")
        if p == "/hub.ico":
            with open(os.path.join(HERE, "hub.ico"), "rb") as f:
                return self.send(f.read(), "image/x-icon")
        if p == "/api/summary":
            out = summary()
            out["update"] = updater.status()
            out["boot"] = BOOT
            out["alerts"] = {"settings": alerts.settings(), "recent": alerts.STATE["recent"][:5]}
            return self.send(out)
        if p == "/api/update":
            return self.send(updater.status())
        if p == "/api/drivers":
            return self.send(drivers.state())
        if p == "/api/specs":
            return self.send(specs.state())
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
        if p == "/api/specs/scan":
            threading.Thread(target=specs.scan, daemon=True).start()
            return self.send({"ok": True})
        if p == "/api/drivers/check":
            drivers.check_all()
            return self.send({"ok": True})
        if p == "/api/drivers/wu/search":
            threading.Thread(target=drivers.wu_search, daemon=True).start()
            return self.send({"ok": True})
        if p == "/api/drivers/wu/install":
            ids = [str(i) for i in (b.get("ids") or [])][:50]
            threading.Thread(target=drivers.wu_install, args=(ids,), daemon=True).start()
            return self.send({"ok": True})
        if p == "/api/drivers/open":
            return self.send({"ok": drivers.open_target(str(b.get("what")))})
        if p == "/api/alerts/settings":
            s2 = {}
            if "alerts" in b: s2["alerts"] = bool(b["alerts"])
            if b.get("alert_level") in ("danger", "risky"): s2["alert_level"] = b["alert_level"]
            if "alert_sound" in b: s2["alert_sound"] = bool(b["alert_sound"])
            return self.send(alerts.save_settings(**s2))
        if p == "/api/alerts/test":
            threading.Thread(target=alerts.test, daemon=True).start()
            return self.send({"ok": True})
        if p == "/api/update/check":
            return self.send(updater.check())
        if p == "/api/update/apply":
            threading.Thread(target=updater.apply, args=(restart_self,), daemon=True).start()
            return self.send({"ok": True})
        if p == "/api/action":
            act = ACTIONS.get(b.get("id"))
            if not act:
                return self.send({"error": "unknown action"}, code=400)
            key, path, body = act
            try:
                return self.send(post_json(APPS[key]["port"], path, body))
            except urllib.error.HTTPError as e:
                try:
                    msg = json.loads(e.read()).get("error")
                except Exception:
                    msg = None
                return self.send({"error": msg or f"{APPS[key]['name']} refused ({e.code})"}, code=e.code)
            except Exception as e:
                return self.send({"error": f"{APPS[key]['name']} isn't responding yet ({e})"}, code=502)
        self.send({"error": "not found"}, code=404)


def kill_tools():
    """Stop all three tools, including copies this hub didn't start itself."""
    stop_children()
    try:
        import psutil
        for pr in psutil.process_iter(["cmdline"]):
            cl = " ".join(pr.info.get("cmdline") or [])
            if pr.pid != os.getpid() and HERE in cl and any(a["script"] in cl for a in APPS.values()):
                pr.terminate()
    except Exception:
        pass
    time.sleep(1.5)


def restart_self():
    """After an update: stop the tools, start the new version of the hub, and exit this one."""
    global STOPPING
    STOPPING = True
    log("restarting after update to", updater.current_version())
    kill_tools()
    subprocess.Popen([sys.executable, os.path.join(HERE, "hub.py")], cwd=HERE, creationflags=NOWIN,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os._exit(0)


def main():
    global DEMO
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()
    DEMO = a.demo
    log("PC Command Center starting")
    atexit.register(stop_children)
    srv = None
    for _ in range(40):  # after an update the old copy may need a moment to let go of the port
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
            break
        except OSError:
            time.sleep(0.5)
    if srv is None:
        log("port", a.port, "is busy - another copy is already running")
        return
    threading.Thread(target=supervise, daemon=True).start()
    threading.Thread(target=updater.auto_check_loop, daemon=True).start()
    threading.Thread(target=alerts.loop, args=(health_summary,), daemon=True).start()
    if sys.stdout:
        print(f"PC Command Center running -> http://localhost:{a.port}")
    try:
        srv.serve_forever()
    finally:
        stop_children()


if __name__ == "__main__":
    main()
