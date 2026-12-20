"""
One-click updates for PC Command Center.

The app reads update.json -> "manifest": a small version.json published with each release:
    {"version": "1.4.0", "notes": ["What changed", "..."], "zip": "https://codeload.github.com/<owner>/<repo>/zip/refs/heads/main"}
"Update now" downloads that zip, keeps your settings and history, swaps in the new program files (a backup of the old
ones is kept), and restarts the background service. Downloads are only accepted from GitHub over HTTPS.
"""
import io, json, os, re, shutil, subprocess, sys, threading, time, urllib.request, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ALLOWED_HOSTS = ("raw.githubusercontent.com", "github.com", "codeload.github.com", "objects.githubusercontent.com")
# never overwritten: your own settings (new defaults arrive through config.default.json / merged game lists)
USER_FILES = {"health/config.json", "boost/config.json"}
CODE_EXT = (".py", ".pyw", ".html", ".json", ".ico", ".ps1", ".md", ".txt", ".bat")
FOLDERS = ("", "health", "shield", "boost")
NOWIN = 0x08000000 if os.name == "nt" else 0

STATE = {"current": None, "latest": None, "notes": [], "available": False, "checking": False, "applying": False,
         "step": None, "error": None, "checked": None, "configured": False, "done": False}


def _read(name, default=None):
    try:
        with open(os.path.join(HERE, name), encoding="utf-8-sig") as f:
            return f.read()
    except Exception:
        return default


def current_version():
    return (_read("VERSION", "0.0.0") or "0.0.0").strip()


def manifest_url():
    try:
        return (json.loads(_read("update.json", "{}") or "{}").get("manifest") or "").strip()
    except Exception:
        return ""


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4]) or (0,)


def _get(url, timeout=30, limit=40 * 2**20):
    m = re.match(r"^https://([^/]+)/", url or "")
    if not m or m.group(1).lower() not in ALLOWED_HOSTS:
        raise ValueError("Updates can only come from GitHub")
    req = urllib.request.Request(url, headers={"User-Agent": "PCCommandCenter-updater", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Update file is unexpectedly large")
    return data


def status():
    STATE["current"] = current_version()
    STATE["configured"] = bool(manifest_url())
    return dict(STATE)


def check():
    if STATE["checking"] or STATE["applying"]:
        return status()
    url = manifest_url()
    STATE.update(checking=True, error=None, current=current_version(), configured=bool(url))
    try:
        if not url:
            raise ValueError("Updates aren't set up yet")
        man = json.loads(_get(url + ("&" if "?" in url else "?") + f"t={int(time.time())}", 20, 2**20))
        STATE.update(latest=str(man.get("version")), notes=[str(n) for n in (man.get("notes") or [])][:12],
                     available=vtuple(man.get("version")) > vtuple(STATE["current"]), zip=man.get("zip"),
                     checked=time.time())
    except Exception as e:
        STATE["error"] = f"Couldn't check for updates: {e}"
    finally:
        STATE["checking"] = False
    return status()


def _package_root(zf):
    names = zf.namelist()
    for n in names:
        if n.startswith("/") or ".." in n.split("/") or ":" in n:
            raise ValueError("Update file looks wrong (unsafe paths)")
    hubs = [n for n in names if n.endswith("hub.py") and n.count("/") <= 2]
    if not hubs:
        raise ValueError("Update file doesn't contain PC Command Center")
    return min(hubs, key=len)[:-len("hub.py")]


def _merge_games(new_cfg_bytes):
    """New games added in an update join your own list; your switches stay as you set them."""
    path = os.path.join(HERE, "boost", "config.json")
    try:
        new = json.loads(new_cfg_bytes.decode("utf-8-sig"))
        with open(path, encoding="utf-8-sig") as f:
            mine = json.load(f)
        for k, v in (new.get("games") or {}).items():
            mine.setdefault("games", {}).setdefault(k, v)
        for k, v in new.items():
            mine.setdefault(k, v)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(mine, f, indent=2)
    except Exception:
        pass


def apply(restart):
    """Download and install the latest version, then call restart()."""
    if STATE["applying"]:
        return
    STATE.update(applying=True, error=None, step="Checking for the newest version…", done=False)
    try:
        check()
        if STATE.get("error"):
            raise ValueError(STATE["error"])
        if not STATE["available"]:
            raise ValueError("You already have the newest version")
        STATE["step"] = "Downloading the update…"
        zf = zipfile.ZipFile(io.BytesIO(_get(STATE["zip"], 120)))
        root = _package_root(zf)
        files = {}
        for n in zf.namelist():
            if not n.startswith(root) or n.endswith("/"):
                continue
            rel = n[len(root):]
            folder = rel.rsplit("/", 1)[0] if "/" in rel else ""
            if folder not in FOLDERS or not (rel.endswith(CODE_EXT) or rel == "VERSION"):
                continue
            files[rel] = zf.read(n)
        for need in ("hub.py", "VERSION", "health/pchealth.py", "shield/pcshield.py", "boost/gameboost.py"):
            if need not in files:
                raise ValueError(f"Update is incomplete ({need} missing)")

        STATE["step"] = "Installing…"
        old = current_version()
        backup = os.path.join(HERE, "backup", old)
        shutil.rmtree(backup, ignore_errors=True)
        written = []
        try:
            for rel, data in files.items():
                if rel in USER_FILES:
                    if rel == "boost/config.json":
                        _merge_games(data)
                    if os.path.exists(os.path.join(HERE, rel)):
                        continue
                dst = os.path.join(HERE, *rel.split("/"))
                if os.path.exists(dst):
                    b = os.path.join(backup, *rel.split("/"))
                    os.makedirs(os.path.dirname(b), exist_ok=True)
                    shutil.copy2(dst, b)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = dst + ".new"
                with open(tmp, "wb") as f:
                    f.write(data)
                os.replace(tmp, dst)
                written.append(rel)
        except Exception:
            for rel in written:  # put the old version back
                b = os.path.join(backup, *rel.split("/"))
                if os.path.exists(b):
                    shutil.copy2(b, os.path.join(HERE, *rel.split("/")))
            raise

        if "requirements.txt" in files:
            STATE["step"] = "Updating components…"
            py = sys.executable
            if py.lower().endswith("pythonw.exe"):
                py = py[:-len("pythonw.exe")] + "python.exe"
            try:
                subprocess.run([py, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                                os.path.join(HERE, "requirements.txt")], creationflags=NOWIN, capture_output=True, timeout=300)
            except Exception:
                pass
        STATE.update(step="Restarting…", done=True, available=False, current=current_version())
        threading.Timer(1.0, restart).start()
    except Exception as e:
        STATE.update(error=str(e), step=None)
    finally:
        STATE["applying"] = False


def auto_check_loop(every_hours=6):
    time.sleep(60)
    while True:
        if manifest_url():
            check()
        time.sleep(every_hours * 3600)
