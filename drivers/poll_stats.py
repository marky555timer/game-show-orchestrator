"""drivers/poll_stats.py
Lobby poll results, kept for good (2026-12-13, operator).

The phones' lobby poll ("Best karaoke move?" ..., config.LOBBY_POLLS, web/remote_server.py) used to keep
its votes only for the few minutes a poll was up. This keeps every poll's answers across poll slots,
nights and app restarts, for the admin page's Lobby polls card.

One vote per person per question: a person is their name (trimmed, any case), so a returning player
who signs up with the same name replaces their old vote instead of adding a second one -- and so does
someone who changes their mind. Bots never count. Votes are stored as the option's TEXT, so
reordering or adding options in config.LOBBY_POLLS keeps the old answers where they belong.

File: poll_stats.json in the app folder -- {question: {"votes": {name_key: option text}, "updated": ts}}.
"""
import json
import os
import threading
import time

import config

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "poll_stats.json")
_lock = threading.Lock()
_data = None


def _load():
    global _data
    if _data is not None:
        return _data
    try:
        with open(_PATH, encoding="utf-8") as f:
            d = json.load(f)
        _data = d if isinstance(d, dict) else {}
    except FileNotFoundError:
        _data = {}
    except Exception as e:
        print(f"[POLLS] Couldn't read {_PATH}: {e} -- starting empty.")
        _data = {}
    return _data


def _save():
    try:
        tmp = _PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _PATH)
    except Exception as e:
        print(f"[POLLS] Couldn't save {_PATH}: {e}")


def voter_key(name):
    return " ".join(str(name or "").split()).lower()


def record(question, option, name):
    """A phone's vote. Returns False when there's no usable name."""
    key = voter_key(name)
    if not key or not question or not option:
        return False
    with _lock:
        d = _load()
        q = d.setdefault(question, {"votes": {}, "updated": 0.0})
        if q["votes"].get(key) == option:
            return True
        q["votes"][key] = option
        q["updated"] = time.time()
        _save()
    return True


def summary():
    """Every configured poll (in config order), then any retired ones that still have votes:
    [{"question", "options": [{"text", "votes", "pct"}], "voters", "updated"}]."""
    with _lock:
        d = json.loads(json.dumps(_load()))
    out, seen = [], set()
    entries = [(p[0], list(p[1])) for p in config.LOBBY_POLLS]
    entries += [(q, []) for q in d if q not in {e[0] for e in entries}]
    for question, options in entries:
        if question in seen:
            continue
        seen.add(question)
        votes = (d.get(question) or {}).get("votes") or {}
        counts = {}
        for opt in votes.values():
            counts[opt] = counts.get(opt, 0) + 1
        texts = options + sorted(t for t in counts if t not in options)   # retired options keep their votes
        total = sum(counts.values())
        out.append({"question": question, "voters": total, "retired": not options,
                    "updated": (d.get(question) or {}).get("updated", 0.0),
                    "options": [{"text": t, "votes": counts.get(t, 0),
                                 "pct": round(100.0 * counts.get(t, 0) / total) if total else 0} for t in texts]})
    return out
