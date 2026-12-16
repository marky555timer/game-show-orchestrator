# drivers/simon_intro_show.py
"""The Simon intro jingle's choreography (2026-12-14, operator: "transcribe, synchronize a presentation ...
emphasis on dramatic graphical presentation, a moving title card for this vaudeville type show").

audio/gameMusic/simon_intro_cues.json (built by tools/simon_intro/build_cues.py from a Whisper
transcription + beat track of simon.wav) holds the lyric words, the pad-light hits and the effect windows.
The TV title card (tools/simon_intro/show.html, rendered to video), the LED panels
(graphics/matrix_canvas.py::_render_simon_intro_show) and the pads / marquee / physical buttons
(drivers/simon_engine.py::_update_intro) all read it, so they stay in step with each other.

Everything is a pure function of `el`, seconds since the jingle started. If the cue file is missing or
belongs to a different simon.wav (length check), available() is False and the old rotation runs instead.
"""
import json
import os
import wave

import config

_PATH = config.resource_path("audio", "gameMusic", "simon_intro_cues.json")
_cues = None
_ok = None


def _load():
    global _cues, _ok
    if _ok is not None:
        return _ok
    _ok = False
    try:
        with open(_PATH, "r", encoding="utf-8") as f:
            c = json.load(f)
        w = wave.open(config.SIMON_INTRO_SOUND_PATH)
        length = w.getnframes() / float(w.getframerate())
        w.close()
        if abs(length - float(c.get("length", 0))) > 0.25:
            print(f"[SIMON INTRO] cue file is for a {c.get('length')}s song, simon.wav is {length:.2f}s -- not used")
            return False
        c["hits"].sort(key=lambda h: h["t"])
        words = []
        for li, line in enumerate(c["lines"]):
            for w_ in line["words"]:
                words.append((float(w_["t"]), w_["w"], li))
        words.sort()
        c["_words"] = words
        _cues = c
        _ok = True
    except (OSError, ValueError, KeyError, wave.Error) as e:
        print(f"[SIMON INTRO] no choreography ({e}); using the plain rotation")
    return _ok


def available():
    return _load()


def cues():
    return _cues if _load() else None


def length():
    return float(_cues["fx"]["end"]) if _load() else 0.0


def fx(name):
    """(start, end) of an effect window, or (None, None)."""
    if not _load():
        return (None, None)
    v = _cues["fx"].get(name)
    if isinstance(v, list) and len(v) == 2:
        return (v[0], v[1])
    return (None, None)


def in_fx(name, el):
    a, b = fx(name)
    return a is not None and b is not None and a <= el < b


def pad_levels(el):
    """0..1 brightness per pad (green, red, yellow, blue) at `el`: on for the hit, a short tail after."""
    lv = [0.0, 0.0, 0.0, 0.0]
    if not _load():
        return lv
    for h in _cues["hits"]:
        if h["t"] > el:
            break
        x = el - h["t"]
        if x < h["d"]:
            v = 1.0
        elif x < h["d"] + 0.15:
            v = 1.0 - (x - h["d"]) / 0.15
        else:
            continue
        for p in h["pads"]:
            lv[p] = max(lv[p], v)
    if in_fx("history", el):
        lv = [0.0] * 4
    return lv


def hits_between(a, b):
    """Hits that start in (a, b] -- the engine fires the physical LEDs from these."""
    if not _load():
        return []
    return [h for h in _cues["hits"] if a < h["t"] <= b]


def word_at(el):
    """(word, started_at, line_index) of the word being sung, or None between lines."""
    if not _load():
        return None
    cur = None
    for t, w, li in _cues["_words"]:
        if t > el:
            break
        cur = (w, t, li)
    if cur is None:
        return None
    line = _cues["lines"][cur[2]]
    if el >= float(line["end"]) and cur[2] == len(_cues["lines"]) - 1:
        return None
    if el >= float(line["end"]):
        return None
    return cur


def line(li):
    return _cues["lines"][li] if _load() else None


def finale_simons():
    return list(_cues["finale_simons"]) if _load() else []


def final_hit():
    return float(_cues["final_hit"]) if _load() else 0.0


def land():
    return float(_cues["land"]) if _load() else 0.0


def last_beat(el):
    if not _load():
        return None
    b = None
    for x in _cues["beats"]:
        if x > el:
            break
        b = x
    return b


def beat_pads(el, lag=0.03):
    """The DMX rig's colours (2026-12-14, operator: "the colours of the game as presented, in tempo changes
    only"): for the beat that began at or before `el`, the pads of the latest hit at or before that beat.
    Holds until the next beat. None before the first hit; [] while the pads are dark (the HISTORY yank)."""
    if not _load():
        return None
    b = last_beat(el)
    if b is None:
        return None
    if in_fx("history", b):
        return []
    cur = None
    for h in _cues["hits"]:
        if h["t"] > b + lag:
            break
        cur = h["pads"]
    return cur


def slams():
    """Line-opening "SIMON," words -- the big hits."""
    if not _load():
        return []
    return [float(l["words"][0]["t"]) for l in _cues["lines"] if l["words"][0]["w"].startswith("SIMON")]
