"""
Temperature alerts: a pop-up (and a sound) when your CPU or GPU runs too hot, for example mid-game.

Uses the same ratings as PC Health (your temperature chart, adjusted for how hard each part is working):
  * Danger -> alert right away
  * Risky  -> alert if it stays Risky for 20 seconds (only when "Risky and Danger" is chosen)
The same part won't alert again for 10 minutes unless it gets worse.
"""
import json, os, socket, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.join(HERE, "hub_settings.json")
NOWIN = 0x08000000 if os.name == "nt" else 0
LEVELS = ["Ideal", "Good", "Risky", "Danger"]
DEFAULTS = {"alerts": True, "alert_level": "danger", "alert_sound": True}
RISKY_HOLD = 20
COOLDOWN = 600

STATE = {"recent": [], "last_check": None}
_since = {}   # part -> when it first reached Risky
_last = {}    # part -> (time, level) of its last alert


def settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except Exception:
        pass
    return s


def save_settings(**kw):
    s = settings()
    s.update({k: v for k, v in kw.items() if k in DEFAULTS})
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    return s


def popup(title, body, level, view="health"):
    """Show the alert window through the desktop app (starting it if it isn't open)."""
    msg = json.dumps({"title": title, "body": body, "level": level, "view": view})
    if settings().get("alert_sound"):
        try:
            import winsound
            winsound.MessageBeep(0x30 if level >= 3 else 0x40)
        except Exception:
            pass
    try:
        with socket.create_connection(("127.0.0.1", 8791), timeout=1.5) as s:
            s.sendall(("alert:" + msg).encode("utf-8"))
        return True
    except OSError:
        pass
    try:
        subprocess.Popen([sys.executable, os.path.join(HERE, "app.pyw"), "--alert", msg], cwd=HERE,
                         creationflags=NOWIN, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def evaluate(health, now=None):
    """Look at one PC Health reading; returns the alerts to show."""
    now = now or time.time()
    s = settings()
    STATE["last_check"] = now
    if not s["alerts"] or not health or health.get("error"):
        return []
    out = []
    gaming = (health.get("gaming") or {})
    for part in ("cpu", "gpu"):
        p = health.get(part) or {}
        lvl, temp = p.get("level"), p.get("temp")
        if lvl is None or temp is None:
            _since.pop(part, None)
            continue
        if lvl < 2:
            _since.pop(part, None)
            continue
        _since.setdefault(part, now)
        fire = lvl >= 3 or (s["alert_level"] == "risky" and now - _since[part] >= RISKY_HOLD)
        if not fire:
            continue
        lt, ll = _last.get(part, (0, -1))
        if now - lt < COOLDOWN and lvl <= ll:
            continue
        _last[part] = (now, lvl)
        name = part.upper()
        where = f" while playing {gaming.get('game')}" if gaming.get("active") and gaming.get("game") else ""
        a = {"ts": now, "part": name, "level": lvl, "temp": round(temp),
             "title": f"{name} is {'too hot' if lvl >= 3 else 'running hot'}: {round(temp)}°C",
             "body": (f"{LEVELS[lvl]} for {p.get('state') or 'its'} load{where}. "
                      + ("Save and exit the game if it keeps climbing, and check fans and airflow."
                         if lvl >= 3 else "Keep an eye on it; check airflow if it keeps rising."))}
        out.append(a)
    if out:
        STATE["recent"] = (out + STATE["recent"])[:20]
    return out


def loop(get_health):
    while True:
        try:
            for a in evaluate(get_health()):
                popup(a["title"], a["body"], a["level"])
        except Exception:
            pass
        time.sleep(5)


def test():
    popup("Test alert: GPU 84°C", "This is what a temperature alert looks like. It appears on top of other windows "
          "and goes away by itself.", 2)
