"""drivers/question_sync.py
Keeps this machine's questions (track_cache.json) in step with the ONE master
copy online, https://triviacade.com/play/questions/ (the triviacade-site repo's
play/questions/, 2026-11-28). A change made on any machine, or on the web page,
reaches every other machine on its next sync.

How a sync works (one POST to api.php?a=pi/qsync):
  * Up: what changed here since the last sync. question_sync_state.json keeps,
    per question id, the song, a fingerprint of the question as last agreed
    with the server, and the server revision it came from. Comparing
    track_cache.json against that finds every add / edit / delete, whoever
    made it (the audit page, the AI fill, a loader script) -- no write path
    needs to know about syncing.
  * Down: everything the server changed after our last revision, plus its
    final word on every question we sent. That is written into the working
    copy, and becomes the new "last agreed".

The server decides (play/questions/_q.php): it applies a change based on its
current revision, or one that continues from its copy (history contains
everything it has, and more); anything else goes to the conflict list on the
web page for a person to pick, and this machine takes the online version
meanwhile. Nothing is overwritten silently in either direction.

Safety catches here:
  * More than config.QUESTION_SYNC_MAX_DELETES deletes in one go are held back
    (a damaged or emptied track_cache.json must never empty the master copy);
    `python tools/question_sync.py allow-deletes` lets them through once.
  * A local edit made while a sync is in flight is never overwritten by it:
    that question is left for the next sync, which sends it.
  * "take" (the PC's join mode) refuses to run against an empty master copy,
    and backs up the file it replaces.
"""
import hashlib
import json
import os
import shutil
import socket
import threading
import time

import config

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

_BASE = os.path.dirname(config.TRACK_CACHE_PATH)
STATE_FILE = os.path.join(_BASE, "question_sync_state.json")
ALLOW_DELETES_FILE = os.path.join(_BASE, "question_sync_allow_deletes")

_lock = threading.Lock()
_wake = threading.Event()
_applying = threading.local()
_status = {"machine": "", "last_ok": 0.0, "last_error": "", "rev": 0, "pending": 0,
           "held_deletes": 0, "conflicts": 0, "last_result": {}, "url": config.QUESTION_SYNC_URL}


def machine_name():
    role = "practice" if getattr(config, "PRACTICE_RIG", False) else ("PC" if os.name == "nt" else "rig")
    host = "".join(c for c in socket.gethostname() if c.isalnum() or c in "-._")[:24]
    return f"{role}-{host}" if host else role


def _fp(q):
    return hashlib.sha1(json.dumps(q, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st.get("base"), dict):
            return st
    except (FileNotFoundError, ValueError):
        pass
    return None


def _save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_FILE)


def _index(cache):
    """qid -> (song key, question) for every question with an id."""
    out = {}
    for key, lst in cache.items():
        for q in lst or []:
            if isinstance(q, dict) and q.get("qid"):
                out[q["qid"]] = (key, q)
    return out


def _library():
    from drivers.music_library import music_library, sanitize_track_key
    songs = sorted(({"key": sanitize_track_key(t["title"], t["artist"]), "title": t["title"], "artist": t["artist"]}
                    for t in music_library.all_tracks()), key=lambda s: s["key"])
    h = hashlib.sha256(json.dumps(songs, sort_keys=True).encode()).hexdigest()[:16]
    return songs, h


def _limits():
    return {"target": config.TRACK_QUESTIONS_PER_TRACK, "short_max": config.QUESTION_SHORT_MAX_CHARS,
            "short_choice_max": config.QUESTION_SHORT_CHOICE_MAX_CHARS,
            "long_max": config.QUESTION_LONG_MAX_CHARS, "long_choice_max": config.QUESTION_LONG_CHOICE_MAX_CHARS}


def _post(body, timeout=120.0):
    r = requests.post(f"{config.QUESTION_SYNC_API_URL}?a=pi/qsync", json=body,
                      headers={"X-Trivia-Key": config.TUNNEL_REDIRECT_SECRET}, timeout=timeout)
    r.raise_for_status()
    d = r.json()
    if not d.get("ok"):
        raise RuntimeError(d.get("error") or "server said no")
    return d


def _diff(local, base):
    """This machine's changes since the last agreed copy."""
    changes = []
    for qid, (key, q) in local.items():
        b = base.get(qid)
        if b is None:
            changes.append({"op": "put", "qid": qid, "key": key, "base": 0, "q": q})
        elif b["h"] != _fp(q) or b["k"] != key:
            changes.append({"op": "put", "qid": qid, "key": key, "base": b["r"], "q": q})
    for qid, b in base.items():
        if qid not in local:
            changes.append({"op": "del", "qid": qid, "key": b["k"], "base": b["r"]})
    return changes


def sync_once(take=False):
    """One round trip. take=True: replace this machine's questions with the
    online copy instead of sending its own (the PC's join, or by hand)."""
    from drivers import factoid_engine
    eng = factoid_engine.track_engine
    with _lock:
        st = _load_state()
        joining = st is None
        if joining:
            st = {"rev": 0, "base": {}, "library_hash": ""}
            take = take or config.QUESTION_SYNC_JOIN == "take"
        local = _index(eng.snapshot())
        sent_fp = {qid: _fp(q) for qid, (_k, q) in local.items()}

        changes = [] if take else _diff(local, st["base"])
        dels = [c for c in changes if c["op"] == "del"]
        held = 0
        if len(dels) > config.QUESTION_SYNC_MAX_DELETES:
            if os.path.exists(ALLOW_DELETES_FILE):
                print(f"[QUESTION SYNC] Sending {len(dels)} deletes (allowed by hand).")
                os.remove(ALLOW_DELETES_FILE)
            else:
                held = len(dels)
                changes = [c for c in changes if c["op"] != "del"]
                print(f"[QUESTION SYNC] HELD BACK {held} deletes -- more than {config.QUESTION_SYNC_MAX_DELETES} at once "
                      "looks like a damaged question file. If they are real: python tools/question_sync.py allow-deletes")
        lib, lib_hash = _library()
        body = {"machine": machine_name(), "since": 0 if take else st["rev"], "changes": changes,
                "limits": _limits()}
        if lib_hash != st.get("library_hash") and lib:
            body.update(library=lib, library_hash=lib_hash)
        d = _post(body, timeout=300.0 if (joining or len(changes) > 200) else 60.0)
        if take and int(d.get("rev") or 0) == 0:
            raise RuntimeError("the online copy is empty -- not replacing this machine's questions with nothing")

        items = d.get("items") or {}
        dropped = set((d.get("result") or {}).get("dropped") or [])
        base = st["base"]
        counts = {"in": 0, "skipped": 0}

        def apply(cache):
            cur = {}
            for key, lst in cache.items():
                for i, q in enumerate(lst):
                    if isinstance(q, dict) and q.get("qid"):
                        cur[q["qid"]] = (key, lst, i)

            def unchanged_since_snapshot(qid):
                c = cur.get(qid)
                if c is None:
                    return qid not in sent_fp          # deleted during the call -> leave it for next time
                return sent_fp.get(qid) == _fp(c[1][c[2]])

            for qid in dropped:                         # same question already online under another id
                if qid in cur and unchanged_since_snapshot(qid):
                    key, lst, i = cur.pop(qid)
                    lst[i] = None
            for qid, it in items.items():
                if not unchanged_since_snapshot(qid):
                    counts["skipped"] += 1              # edited here mid-sync: the next sync sends it
                    continue
                q, key = it.get("q"), it.get("k")
                old = cur.get(qid)
                if q is None:
                    if old:
                        old[1][old[2]] = None
                    base.pop(qid, None)
                else:
                    q = dict(q, qid=qid)
                    if old and old[0] == key:
                        if _fp(old[1][old[2]]) != _fp(q):
                            counts["in"] += 1
                        old[1][old[2]] = q
                    else:
                        if old:
                            old[1][old[2]] = None
                        cache.setdefault(key, []).append(q)
                        counts["in"] += 1
                    base[qid] = {"k": key, "h": _fp(q), "r": int(it.get("r") or 0)}
            if take and d.get("full"):
                # the online copy is the whole truth: anything else here goes
                keep = set(items)
                for key, lst in cache.items():
                    for i, q in enumerate(lst):
                        if isinstance(q, dict) and q.get("qid") not in keep:
                            lst[i] = None
                for qid in list(base):
                    if qid not in keep:
                        base.pop(qid)
            for key in list(cache):
                cache[key] = [q for q in cache[key] if q is not None]

        if take and os.path.exists(config.TRACK_CACHE_PATH):
            dest = f"{config.TRACK_CACHE_PATH}.before-take-{time.strftime('%Y%m%d-%H%M%S')}"
            shutil.copy2(config.TRACK_CACHE_PATH, dest)
            print(f"[QUESTION SYNC] Replacing this machine's questions with the online copy (old file kept: {dest}).")
        if items or dropped:
            _applying.on = True
            try:
                eng.edit_all(apply)
            finally:
                _applying.on = False
        st["rev"] = int(d.get("rev") or 0)
        if "library" in body:
            st["library_hash"] = lib_hash
        _save_state(st)

        res = d.get("result") or {}
        pending = len(_diff(_index(eng.snapshot()), base))
        _status.update(machine=body["machine"], last_ok=time.time(), last_error="", rev=st["rev"],
                       pending=pending, held_deletes=held, conflicts=int(d.get("open_conflicts") or 0),
                       last_result={"sent": len(changes), "applied": res.get("applied", 0), "merged": res.get("merged", 0),
                                    "conflicts": res.get("conflicts", 0), "same": res.get("same", 0),
                                    "dropped": len(dropped), "received": counts["in"], "skipped": counts["skipped"]})
        if changes or counts["in"] or dropped or res.get("conflicts"):
            print(f"[QUESTION SYNC] rev {st['rev']}: sent {len(changes)} (applied {res.get('applied', 0)}, "
                  f"continued {res.get('merged', 0)}, conflicts {res.get('conflicts', 0)}, duplicates {len(dropped)}), "
                  f"received {counts['in']}" + (f", {counts['skipped']} left for next sync" if counts["skipped"] else "")
                  + (f". {_status['conflicts']} conflict(s) waiting at {config.QUESTION_SYNC_URL}" if _status["conflicts"] else ""))
        return dict(_status)


def poke():
    """A question was saved here: sync soon."""
    if not getattr(_applying, "on", False):
        _wake.set()


def status():
    s = dict(_status)
    s["machine"] = s["machine"] or machine_name()
    s["joined"] = os.path.exists(STATE_FILE)
    return s


def _loop():
    time.sleep(config.QUESTION_SYNC_FIRST_DELAY_SECONDS)
    last_error = None
    while True:
        try:
            sync_once()
            if last_error:
                print("[QUESTION SYNC] Back in touch with the online question copy.")
            last_error = None
        except Exception as e:
            msg = str(e)[:300]
            _status["last_error"] = msg
            if msg != last_error:
                print(f"[QUESTION SYNC] Sync failed: {msg}")
            last_error = msg
        _wake.wait(config.QUESTION_SYNC_INTERVAL_SECONDS)
        if _wake.is_set():
            time.sleep(config.QUESTION_SYNC_EDIT_SETTLE_SECONDS)   # let a burst of edits finish
            _wake.clear()


def start():
    """main.py, once at startup. Every machine (rig, practice, PC)."""
    if requests is None or not config.QUESTION_SYNC_API_URL:
        print("[QUESTION SYNC] off (no requests module or no URL).")
        return
    from drivers import factoid_engine
    factoid_engine.on_cache_saved(poke)
    _status["machine"] = machine_name()
    threading.Thread(target=_loop, daemon=True, name="question-sync").start()
