"""drivers/night_library.py
Saved nights (2026-12-05): a named list of saved shows played in a row (see
show_engine.set_night). Stored in nights.json in the repo root:

    {"nights": [{"name": "Friday at Joe's", "shows": ["70s rock 3", ...],
                 "updated_at": "..."}],
     "last_loaded": "Friday at Joe's"}

The Setup page saves, loads and deletes them. "last_loaded" is the night most
recently loaded, saved or started on the Setup page; the panel menu's
hands-off auto-start runs it (instead of the last played show) while it still
exists and still has a show this machine knows.
"""
import json
import os
import threading
import time

from drivers import show_library

_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_FILE = os.path.join(_BASE, "nights.json")
_lock = threading.Lock()
_data = None


def _load():
    global _data
    if _data is not None:
        return _data
    _data = {"nights": [], "last_loaded": ""}
    try:
        with open(_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        _data["nights"] = [n for n in raw.get("nights", [])
                           if n.get("name") and isinstance(n.get("shows"), list)]
        _data["last_loaded"] = raw.get("last_loaded") or ""
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[NIGHTS] Could not read {_FILE}: {e}")
    return _data


def _save():
    tmp = _FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_data, f, indent=1)
        os.replace(tmp, _FILE)
    except Exception as e:
        print(f"[NIGHTS] Could not save {_FILE}: {e}")


def _find(name):
    key = (name or "").strip().lower()
    for n in _load()["nights"]:
        if n["name"].strip().lower() == key:
            return n
    return None


def all_nights():
    with _lock:
        return {"nights": [dict(n, shows=list(n["shows"])) for n in _load()["nights"]],
                "last_loaded": _load()["last_loaded"]}


def get(name):
    with _lock:
        n = _find(name)
        return dict(n, shows=list(n["shows"])) if n else None


def save(name, shows):
    """Create or overwrite (same name, any case). Becomes the last loaded night."""
    name = (name or "").strip()[:60]
    shows = [s for s in (shows or []) if s]
    if not name or not shows:
        return None
    with _lock:
        n = _find(name)
        if n is None:
            n = {"name": name}
            _load()["nights"].append(n)
        n["name"] = name
        n["shows"] = shows
        n["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _data["nights"].sort(key=lambda x: x["name"].lower())
        _data["last_loaded"] = name
        _save()
        print(f"[NIGHTS] Saved '{name}': {' -> '.join(shows)}.")
        result = dict(n, shows=list(shows))
    _menu_refresh()
    return result


def delete(name):
    with _lock:
        n = _find(name)
        if n is None:
            return False
        _data["nights"].remove(n)
        if _data["last_loaded"].strip().lower() == n["name"].strip().lower():
            _data["last_loaded"] = ""
        _save()
        print(f"[NIGHTS] Deleted '{n['name']}'.")
    _menu_refresh()
    return True


def _menu_refresh():
    """The panel menu's LOAD list shows nights first (2026-12-10)."""
    try:
        from drivers import panel_menu
        panel_menu.refresh_saves()
    except Exception:
        pass


def mark_loaded(name):
    """name "" = no night (Setup cleared it / started a single show)."""
    with _lock:
        n = _find(name) if name else None
        if name and n is None:
            return False
        new = n["name"] if n else ""
        if _load()["last_loaded"] != new:
            _data["last_loaded"] = new
            _save()
        return True


def autostart_night():
    """The hands-off boot's night: (name, [shows this machine has]) or None."""
    with _lock:
        n = _find(_load()["last_loaded"]) if _load()["last_loaded"] else None
        if not n:
            return None
        shows = [s for s in n["shows"] if show_library.get(s)]
        return (n["name"], shows) if shows else None
