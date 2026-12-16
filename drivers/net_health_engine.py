"""drivers/net_health_engine.py
Connection health for the phone game (2026-10-18).

Phones answer optimistically (web/static/play.html), so ordinary tunnel lag
is hidden from the players -- this module catches the abnormal kind, where
the game itself is in jeopardy:

  * every phone times its own /api/player/question polls and reports the
    last round trip on the next one (record_rtt()); a page going to the
    background says so first ("away", a locked phone is not lag), so most
    phones going quiet at once means they can't reach the game;
  * the Pi pings its router and the internet every few seconds;
  * the cloudflared tunnel's status (drivers/tunnel_engine.py).

snapshot() is the admin page's view (web/remote_server.py's
/api/gamepad/status). level() is "ok" | "warn" | "bad", debounced so one
blip doesn't flash a warning. While it is "bad" with phones signed up:
graphics/matrix_canvas.py blinks a warning sign in panel 2's corner and
holding() keeps the next question from starting (factoid queue advance and
the "Who is this?" teaser) until it recovers, unless the admin pressed
CONTINUE ANYWAY (override_hold()). Music and lights carry on regardless.
"""
import collections
import re
import statistics
import subprocess
import sys
import threading
import time

import config
from state import state

_lock = threading.Lock()
_rtts = {}                      # player_id -> deque of recent round trips (ms)
_pings = {"router": collections.deque(maxlen=config.NET_PING_WINDOW),
          "internet": collections.deque(maxlen=config.NET_PING_WINDOW)}  # ms, or None = lost
_router_ip = None
_started_at = time.time()

_eff = {"level": "ok", "raw": "ok", "raw_since": time.time()}
_override = {"on": False}
_silence_latch = set()          # phones caught going quiet together (see _evaluate)
_cache = {"at": 0.0, "snap": None}

_TIME_RE = re.compile(r"time[=<]\s*([\d.]+)\s*ms", re.I)
_RANK = {"ok": 0, "warn": 1, "bad": 2}


# ------------------------------------------------------------------ input
def record_rtt(player_id, ms):
    """A phone's last poll round trip (play.html sends it with the next poll)."""
    try:
        ms = float(ms)
    except (TypeError, ValueError):
        return
    if not 0 < ms < 120000:
        return
    with _lock:
        d = _rtts.get(player_id)
        if d is None:
            d = _rtts[player_id] = collections.deque(maxlen=5)
        d.append(ms)


def override_hold():
    """Admin CONTINUE ANYWAY: stop holding questions for this spell of
    trouble. Clears itself once the network is back to normal."""
    _override["on"] = True
    _cache["at"] = 0.0
    print("[NET] Admin chose to continue despite network trouble -- questions not held.")


# ---------------------------------------------------------------- pinging
def _default_gateway():
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) > 2 and parts[1] == "00000000":
                    g = int(parts[2], 16)
                    return ".".join(str((g >> s) & 0xFF) for s in (0, 8, 16, 24))
    except OSError:
        pass
    return None


def _ping(host):
    """Round trip in ms, or None if lost."""
    if sys.platform.startswith("win"):
        cmd = ["ping", "-n", "1", "-w", "1000", host]
    else:
        cmd = ["ping", "-c", "1", "-W", "1", host]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return None
    m = _TIME_RE.search(out or "")
    return float(m.group(1)) if m else None


# ------------------------------------------------------------ WiFi details
# 2026-12-14 (operator): when the network is shaky, say what the Pi's own WiFi is doing -- band, channel,
# signal strength (now and the worst lately), link speed, and the retry count climbing. Read on the ping
# thread every WIFI_READ_SECONDS, never on the render path. The rig has no `iw`: /proc/net/wireless gives
# the signal and retries, iwgetid the frequency, nmcli the channel and link rate.
WIFI_READ_SECONDS = 10.0
_wifi = {"iface": None, "dbm": None, "band": "", "channel": None, "mhz": None, "rate": None, "ssid": "",
         "retry_per_min": None, "at": 0.0}
_wifi_hist = collections.deque(maxlen=12)   # (time, dBm, retry counter) -- the last ~2 minutes
_wifi_last = {"at": 0.0}


def _wifi_iface():
    try:
        with open("/proc/net/route") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) > 1 and parts[1] == "00000000":
                    return parts[0]
    except OSError:
        pass
    return None


def _read_wifi():
    iface = _wifi_iface()
    if not iface or not iface.startswith("wl"):
        _wifi.update(iface=iface, dbm=None)
        return
    dbm = retry = None
    try:
        with open("/proc/net/wireless") as f:
            for line in f.readlines()[2:]:
                parts = line.replace(":", " ").split()
                if parts and parts[0] == iface and len(parts) > 9:
                    dbm = int(float(parts[3]))
                    retry = int(parts[8])
    except (OSError, ValueError):
        pass
    mhz = chan = rate = None
    ssid = ""
    try:
        out = subprocess.run(["nmcli", "-t", "-f", "IN-USE,SSID,CHAN,FREQ,RATE", "dev", "wifi", "list",
                              "ifname", iface, "--rescan", "no"], capture_output=True, text=True, timeout=4).stdout
        for line in out.splitlines():
            if line.startswith("*:"):
                f = line.split(":")
                ssid, chan = f[1], int(f[2])
                mhz = int(f[3].split()[0])
                rate = int(f[4].split()[0])
                break
    except Exception:
        pass
    if mhz is None:
        try:
            hz = float(subprocess.run(["iwgetid", iface, "-f", "-r"], capture_output=True, text=True, timeout=4).stdout.strip())
            mhz = int(round(hz / 1e6))
        except Exception:
            pass
    now = time.time()
    if dbm is not None:
        _wifi_hist.append((now, dbm, retry))
    per_min = None
    if len(_wifi_hist) >= 2 and _wifi_hist[0][2] is not None and retry is not None:
        span = now - _wifi_hist[0][0]
        if span > 5 and retry >= _wifi_hist[0][2]:
            per_min = round((retry - _wifi_hist[0][2]) * 60.0 / span)
    band = "" if mhz is None else ("6 GHz" if mhz >= 5925 else "5 GHz" if mhz >= 4900 else "2.4 GHz")
    _wifi.update(iface=iface, dbm=dbm, band=band, channel=chan, mhz=mhz, rate=rate, ssid=ssid,
                 retry_per_min=per_min, at=now)


def _signal_word(dbm):
    if dbm is None:
        return ""
    return "strong" if dbm >= -55 else "good" if dbm >= -67 else "fair" if dbm >= -75 else "weak"


def wifi_info():
    """The Pi's WiFi link as the shaky-network banner shows it (dict; "text" is the one-line version)."""
    w = dict(_wifi)
    w["worst_dbm"] = min((d for _t, d, _r in _wifi_hist), default=None)
    w["signal"] = _signal_word(w["dbm"])
    bits = []
    if w["iface"] and not str(w["iface"]).startswith("wl"):
        bits.append(f"Pi on wired ({w['iface']})")
    elif w["dbm"] is not None or w["band"]:
        head = "Pi WiFi"
        if w["band"]:
            head += f" {w['band']}"
        if w["channel"]:
            head += f" ch {w['channel']}"
        bits.append(head)
        if w["dbm"] is not None:
            sig = f"signal {w['dbm']} dBm ({w['signal']})"
            if w["worst_dbm"] is not None and w["worst_dbm"] <= w["dbm"] - 4:
                sig += f", worst {w['worst_dbm']} in 2 min"
            bits.append(sig)
        if w["rate"]:
            bits.append(f"link {w['rate']} Mbit/s")
        if w["retry_per_min"]:
            bits.append(f"{w['retry_per_min']} resends/min")
        if w["band"] == "2.4 GHz":
            bits.append("not on 5 GHz!")
    w["text"] = " · ".join(bits)
    return w


# ------------------------------------------------------------ day log
# 2026-12-14 (operator: "monitor that as the day goes and we can learn about the link weaknesses" -- the
# venue routers seem to go soft after ~a week, maybe heat). One CSV row a minute in net_log/net_<date>.csv:
# every router / internet ping of that minute summarised, plus the Pi's WiFi and the warning level.
# web/static/net.html charts it (/net).
import csv
import datetime
import os

LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "net_log")
LOG_KEEP_DAYS = 60
LOG_FIELDS = ["time", "router_ms", "router_p90_ms", "router_max_ms", "router_lost_pct",
              "internet_ms", "internet_p90_ms", "internet_max_ms", "internet_lost_pct",
              "signal_dbm", "signal_min_dbm", "resends_per_min", "link_mbit", "band", "channel",
              "level", "phones"]
_minute = {"key": None, "router": [], "internet": [], "dbm": []}


def _summ(samples):
    got = sorted(x for x in samples if x is not None)
    n = len(samples)
    if not n:
        return ["", "", "", ""]
    lost = round(100.0 * (n - len(got)) / n, 1)
    if not got:
        return ["", "", "", lost]
    return [round(statistics.median(got), 1), round(got[min(len(got) - 1, (len(got) * 9) // 10)], 1),
            round(got[-1], 1), lost]


def _write_minute(key, m):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, f"net_{key[:10]}.csv")
        new = not os.path.exists(path)
        snap = _cache.get("snap") or {}
        dbms = [d for d in m["dbm"] if d is not None]
        row = ([key[11:16]] + _summ(m["router"]) + _summ(m["internet"])
               + [round(statistics.median(dbms)) if dbms else "", min(dbms) if dbms else "",
                  _wifi.get("retry_per_min") if _wifi.get("retry_per_min") is not None else "",
                  _wifi.get("rate") or "", _wifi.get("band") or "", _wifi.get("channel") or "",
                  _eff["level"], snap.get("phones_total", "")])
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(LOG_FIELDS)
            w.writerow(row)
        if new:
            _prune_logs()
    except Exception as e:
        print(f"[NET] day log write failed: {e!r}")


def _prune_logs():
    cutoff = (datetime.date.today() - datetime.timedelta(days=LOG_KEEP_DAYS)).isoformat()
    for name in os.listdir(LOG_DIR):
        if name.startswith("net_") and name.endswith(".csv") and name[4:14] < cutoff:
            try:
                os.remove(os.path.join(LOG_DIR, name))
            except OSError:
                pass


def _log_sample(router_ms, internet_ms):
    key = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    if _minute["key"] and key != _minute["key"]:
        _write_minute(_minute["key"], _minute)
        _minute.update(router=[], internet=[], dbm=[])
    _minute["key"] = key
    _minute["router"].append(router_ms)
    _minute["internet"].append(internet_ms)
    _minute["dbm"].append(_wifi.get("dbm"))


def log_days():
    try:
        return sorted((n[4:14] for n in os.listdir(LOG_DIR) if n.startswith("net_") and n.endswith(".csv")),
                      reverse=True)
    except OSError:
        return []


def log_rows(day):
    """One day's rows as dicts (numbers as numbers, blanks as None)."""
    if day not in log_days():
        return []
    out = []
    with open(os.path.join(LOG_DIR, f"net_{day}.csv"), newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            row = {}
            for k, v in r.items():
                if k in ("time", "band", "level"):
                    row[k] = v
                else:
                    try:
                        row[k] = float(v) if v != "" else None
                    except ValueError:
                        row[k] = None
            out.append(row)
    return out


def _ping_loop():
    global _router_ip
    while True:
        if time.time() - _wifi_last["at"] >= WIFI_READ_SECONDS:
            _wifi_last["at"] = time.time()
            try:
                _read_wifi()
            except Exception:
                pass
        if _router_ip is None or int(time.time()) % 60 < config.NET_PING_INTERVAL_SECONDS:
            _router_ip = _default_gateway()
        r = None
        if _router_ip:
            r = _ping(_router_ip)
            with _lock:
                _pings["router"].append(r)
        i = _ping(config.NET_INTERNET_PING_HOST)
        with _lock:
            _pings["internet"].append(i)
        _log_sample(r, i)
        time.sleep(config.NET_PING_INTERVAL_SECONDS)


def start():
    """main.py, once at startup."""
    if not config.NET_HEALTH_ENABLED:
        return
    threading.Thread(target=_ping_loop, daemon=True, name="net-health").start()


# --------------------------------------------------------------- judging
def _ping_stats(samples):
    if not samples:
        return {"loss": 0.0, "rtt_ms": None, "samples": 0, "low_ms": None, "high_ms": None}
    got = sorted(s for s in samples if s is not None)
    # low/high: 10th and 90th percentile round trip -- a wide gap is traffic bursts (2026-12-14)
    return {"loss": round(1 - len(got) / len(samples), 3),
            "rtt_ms": round(statistics.median(got)) if got else None, "samples": len(samples),
            "low_ms": round(got[len(got) // 10]) if got else None,
            "high_ms": round(got[min(len(got) - 1, (len(got) * 9) // 10)]) if got else None}


# ------------------------------------------------------------ likely cause
# 2026-12-14 (operator): when the network is shaky, a best guess at WHERE the weakness is, from what the
# Pi can see. It is a guess -- the banner says "Likely" -- ordered from the rig outward:
#   Pi <-WiFi-> venue router <-> internet <-> Cloudflare tunnel <-> phones
NET_DIAG_WEAK_DBM = -72          # signal at/below this = a weak link to the router
NET_DIAG_RESENDS_HIGH = 150      # WiFi resends per minute that point at radio interference
NET_DIAG_ROUTER_SLOW_MS = 40     # router round trip that's slow for one room's distance
NET_DIAG_BURST_SPREAD_MS = 150   # internet ping swinging this much = bursts of someone else's traffic


def _diagnose(router, internet, tunnel_down, phones_lagging, phones_polling):
    w = wifi_info()
    dbm, worst = w.get("dbm"), w.get("worst_dbm")
    resends = w.get("retry_per_min") or 0
    weak = dbm is not None and (dbm <= NET_DIAG_WEAK_DBM or (worst is not None and worst <= NET_DIAG_WEAK_DBM - 3))
    router_bad = router["samples"] >= 5 and (router["loss"] >= config.NET_ROUTER_LOSS_WARN
                                             or (router["rtt_ms"] or 0) >= NET_DIAG_ROUTER_SLOW_MS)
    inet_bad = internet["samples"] >= 5 and (internet["loss"] >= config.NET_INTERNET_LOSS_WARN
                                             or (internet["rtt_ms"] or 0) >= config.NET_INTERNET_SLOW_MS)
    spread = ((internet.get("high_ms") or 0) - (internet.get("low_ms") or 0)) if internet["samples"] >= 5 else 0
    out = []
    if router_bad:
        if w.get("band") == "2.4 GHz":
            out.append("Pi fell back to 2.4 GHz -- slower and crowded; get it back on 5 GHz")
        if weak:
            out.append(f"weak link from the Pi to the venue router (signal {dbm} dBm"
                       + (f", dips to {worst}" if worst is not None and worst < dbm else "")
                       + ") -- closer, higher, or a clear line of sight")
        elif resends >= NET_DIAG_RESENDS_HIGH:
            out.append(f"radio interference near the rig (signal fine at {dbm} dBm but {resends} resends/min) "
                       "-- other WiFi on the same channel, Bluetooth, microwaves, LED drivers")
        elif dbm is not None:
            out.append(f"the venue router itself (strong WiFi {dbm} dBm, few resends, yet the router answers "
                       "slowly) -- overloaded with guests, or it's struggling")
        else:
            out.append("the link between the Pi and the venue router")
    elif inet_bad:
        out.append(f"poor venue internet (Pi to router fine at {router['rtt_ms']} ms; internet "
                   f"{internet['rtt_ms']} ms, {internet['loss']:.0%} lost)")
    if spread >= NET_DIAG_BURST_SPREAD_MS:
        out.append(f"traffic bursts on the venue line (internet ping swings {internet['low_ms']}-{internet['high_ms']} ms) "
                   "-- someone streaming or uploading")
    if tunnel_down and not router_bad and not inet_bad:
        out.append("the Cloudflare tunnel, not the WiFi (router and internet both answer)")
    if not out and phones_lagging and phones_polling:
        out.append("the phones' side -- the venue guest WiFi or their cell data; the rig's own link looks fine")
    return out


def _phone_status(rtt, silent, away):
    """ok | slow | bad (by round trip) | silent (stopped polling) | away
    (the page told us it went to the background -- a locked phone, not lag)."""
    if away and silent >= 3.0:
        return "away"
    if silent >= config.NET_PHONE_SILENT_SECONDS:
        return "silent"
    if rtt is not None and rtt >= config.NET_PHONE_BAD_MS:
        return "bad"
    if rtt is not None and rtt >= config.NET_PHONE_SLOW_MS:
        return "slow"
    return "ok"


def _ping_text(name, st):
    if not st["samples"]:
        return ""
    t = f"{name} {st['rtt_ms']} ms" if st["rtt_ms"] is not None else f"{name} no reply"
    if st["loss"]:
        t += f", {st['loss']:.0%} lost"
    return t


def _link_text(router, internet):
    """WiFi + pings in one line, for the banner and the log."""
    parts = [wifi_info()["text"], _ping_text("router", router), _ping_text("internet", internet)]
    return " · ".join(p for p in parts if p)


def _evaluate(now):
    players = []
    with _lock:
        rtts = {pid: list(d) for pid, d in _rtts.items()}
        router = _ping_stats(list(_pings["router"]))
        internet = _ping_stats(list(_pings["internet"]))
        for pid in [p for p in _rtts if p not in state.quiz_players]:
            del _rtts[pid]
    for pid, p in list(state.quiz_players.items()):
        silent = now - p.get("last_seen", 0.0)
        if silent > config.NET_PHONE_FORGET_SECONDS:
            continue  # left the game (closed the page long ago)
        r = rtts.get(pid)
        rtt = round(statistics.median(r)) if r else None
        players.append({"player_id": pid, "initials": p.get("initials", "???"), "rtt_ms": rtt,
                        "silent_s": round(silent, 1),
                        "status": _phone_status(rtt, silent, p.get("away", False))})

    reasons = []
    raw = "ok"

    def worse(level, why):
        nonlocal raw
        reasons.append(why)
        if _RANK[level] > _RANK[raw]:
            raw = level

    # Round trips, among phones that are polling right now.
    polling = [p for p in players if p["status"] in ("ok", "slow", "bad")]
    lagging = [p for p in polling if p["status"] != "ok"]
    bad = [p for p in polling if p["status"] == "bad"]
    if len(polling) >= config.NET_MIN_PHONES_FOR_SYSTEM and len(lagging) >= config.NET_SYSTEM_SHARE * len(polling):
        worse("bad" if len(bad) >= config.NET_SYSTEM_SHARE * len(polling) else "warn",
              f"{len(lagging)} of {len(polling)} phones lagging")
    # Mass silence: most of the phones that were polling a moment ago all
    # stopped at once. One phone locking its screen is staggered and says
    # "away" first; an outage cuts everyone off together.
    # The phones caught going quiet are latched, so an outage longer than
    # the look-back still counts until most of them are back.
    by_id = {p["player_id"]: p for p in players}
    if not _silence_latch:
        recent = [p for p in players if p["status"] != "away" and p["silent_s"] <= config.NET_SILENCE_LOOKBACK_SECONDS]
        quiet = [p for p in recent if p["status"] == "silent"]
        if len(recent) >= config.NET_MIN_PHONES_FOR_SYSTEM and len(quiet) >= config.NET_SILENCE_SHARE * len(recent):
            _silence_latch.update(p["player_id"] for p in recent)
    if _silence_latch:
        latched = [by_id[pid] for pid in _silence_latch if pid in by_id and by_id[pid]["status"] != "away"]
        quiet = [p for p in latched if p["status"] == "silent"]
        if len(latched) >= config.NET_MIN_PHONES_FOR_SYSTEM and len(quiet) >= config.NET_SILENCE_SHARE * len(latched):
            worse("bad", f"{len(quiet)} of {len(latched)} phones stopped reaching the game")
            lagging = lagging + quiet
        else:
            _silence_latch.clear()
    if router["samples"] >= 5:
        if router["loss"] >= config.NET_ROUTER_LOSS_BAD:
            worse("bad", f"Pi losing {router['loss']:.0%} of packets to the router")
        elif router["loss"] >= config.NET_ROUTER_LOSS_WARN:
            worse("warn", f"Pi losing {router['loss']:.0%} of packets to the router")
    if internet["samples"] >= 5:
        if internet["loss"] >= config.NET_INTERNET_LOSS_BAD:
            worse("bad", f"internet losing {internet['loss']:.0%} of packets")
        elif internet["loss"] >= config.NET_INTERNET_LOSS_WARN:
            worse("warn", f"internet losing {internet['loss']:.0%} of packets")
        elif internet["rtt_ms"] and internet["rtt_ms"] >= config.NET_INTERNET_SLOW_MS:
            worse("warn", f"internet slow ({internet['rtt_ms']} ms)")
    try:
        from drivers import tunnel_engine
        tunnel = tunnel_engine.get_status()
        if tunnel_engine.get_current_tunnel_url() == "" and tunnel not in ("disabled", "not_installed") \
                and now - _started_at > config.NET_TUNNEL_GRACE_SECONDS:
            worse("bad", "tunnel down -- phones can't reach the game")
    except Exception:
        tunnel = "unknown"

    diagnosis = _diagnose(router, internet, "tunnel down" in " ".join(reasons), len(lagging), len(polling))         if raw != "ok" or _eff["level"] != "ok" else []

    # Debounce: worse only after it has lasted NET_RED_CONFIRM_SECONDS,
    # better only after NET_GREEN_CONFIRM_SECONDS.
    if raw != _eff["raw"]:
        _eff["raw"], _eff["raw_since"] = raw, now
    held = now - _eff["raw_since"]
    if _RANK[raw] > _RANK[_eff["level"]] and held >= config.NET_RED_CONFIRM_SECONDS:
        _eff["level"] = raw
        print(f"[NET] Network {raw.upper()}: {'; '.join(reasons)} | {_link_text(router, internet)}"
              + (f" | likely: {'; '.join(diagnosis)}" if diagnosis else ""))
    elif _RANK[raw] < _RANK[_eff["level"]] and held >= config.NET_GREEN_CONFIRM_SECONDS:
        _eff["level"] = raw
        print(f"[NET] Network back to {raw.upper()}.")
    if _eff["level"] == "ok":
        _override["on"] = False

    level = _eff["level"]
    holding = (level == "bad" and config.NET_HOLD_QUESTIONS and not _override["on"]
               and any(p["status"] != "away" for p in players))
    if level == "bad":
        headline = "NETWORK TROUBLE: " + ("; ".join(reasons) or "recovering")
    elif level == "warn":
        headline = "Network shaky: " + ("; ".join(reasons) or "recovering")
    else:
        headline = ""
    order = {"bad": 0, "silent": 1, "slow": 2, "ok": 3, "away": 4}
    players.sort(key=lambda p: (order.get(p["status"], 9), p["initials"]))
    return {"level": level, "raw": raw, "headline": headline, "reasons": reasons, "holding": holding,
            "override": _override["on"], "phones_total": len(players), "phones_lagging": len(lagging),
            "players": players, "router": router, "internet": internet, "tunnel": tunnel,
            "wifi": wifi_info(), "link": _link_text(router, internet) if level != "ok" else "",
            "diagnosis": diagnosis if level != "ok" else []}


_eval_lock = threading.Lock()


def snapshot():
    """Read by the render loop every frame and by web threads -- recomputed at
    most twice a second."""
    with _eval_lock:
        now = time.time()
        if _cache["snap"] is None or now - _cache["at"] >= 0.5:
            _cache["snap"] = _evaluate(now)
            _cache["at"] = now
        return _cache["snap"]


def level():
    return snapshot()["level"] if config.NET_HEALTH_ENABLED else "ok"


def holding():
    """True while questions should wait for the network to recover."""
    return config.NET_HEALTH_ENABLED and snapshot()["holding"]


def show_on_panels():
    """The machine's own warning sign: only when phones are in the game."""
    return config.NET_HEALTH_ENABLED and bool(state.quiz_players) and snapshot()["level"] == "bad"
