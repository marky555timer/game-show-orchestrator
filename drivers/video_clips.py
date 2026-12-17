"""drivers/video_clips.py
Video clips (2026-12-17, operator): a "video shoot mode" inside the Pitch Demo (/pitch) for filming short
trivia videos -- a tool for the camera, not a show feature. Each clip in CLIPS is one button on /pitch.

A clip runs as steps, each a pure function of time like drivers/pitch_demo.py:

  standby   everything dark; START on /pitch (or any panel button, a second later) runs the take
  intro     the clip's song plays from the top; the bulbs come on one by one
  ask       Q1 on the board: the question on panels 1+2, the four choices dropping onto panels 3-6 in turn
            (green / red / yellow / blue, as in the show); the host answers on a panel button
  answered  right or wrong on the board (the right answer lit, the others dropped)
  q2        the board teases the phone question ("But wait!") -- the phones have it the whole time
  reveal    any panel button: the reveal ("NEVER!") and the list under it, held until START OVER

The phones: while a clip is up, every player phone at /play (joined or not) skips the lobby and shows the
clip's phone question in the normal answer view, with no timer, so it stays put for the camera and a
screenshot. START OVER (or any panel button on the reveal) puts everything back to standby for the next take
and clears every phone's pick.

Pitch Demo owns the outputs (every hook asks pitch_demo.active() first); while a clip is up pitch_demo's
mode is "video" and its looks hand over to the functions here.
"""
import math
import os
import threading
import time

import config
from state import state

CLIPS = [
    {
        "id": "ccr",
        "label": "Video 1: CCR",
        "song": "Creedence Clearwater Revival - Bad Moon Rising.mp3",
        "ask_at": 2.0,                        # seconds into the song when the board asks Q1
        "board_q": ["Name the", "band!"],     # panels 1+2, two 8-px lines (64 px wide)
        "choices": ["Eagles", "CCR", "Byrds", "Doors"],    # panels 3-6 = green, red, yellow, blue
        "correct": 1,
        "right_text": "Correct!",
        "wrong_text": "It's CCR!",
        "answer_hold": 3.5,                   # the result stays up this long, then the board teases Q2
        "board_q2": ["But wait!", "Did CCR ever", "have a #1?", "Ever??"],
        "phone_q": "But wait! Did CCR ever have a #1 hit? Ever??",
        "phone_choices": ["Yes — “Proud Mary”", "Yes — “Bad Moon Rising”",
                          "Yes — “Have You Ever Seen the Rain”", "Never!"],
        "reveal": "NEVER!",
        "reveal_sub": ["Five #2s,", "zero #1s!"],
        "reveal_list": [("Proud Mary", 1969), ("Bad Moon Rising", 1969), ("Green River", 1969),
                        ("Travelin' Band", 1970), ("Lookin' Out My Back Door", 1970)],
    },
]

CHOICE_STEP = 0.45        # the choices drop onto panels 3-6 this far apart
Q2_MIN = 1.5              # q2 must be up this long before a button reveals (no double-press skip)
REVEAL_RESET_AFTER = 3.0  # on the reveal, a panel button after this long = START OVER
SUB_AT = 1.5              # reveal: the flash, then the sub lines...
LIST_AT = 4.0             # ...then the list, one entry every LIST_STEP
LIST_STEP = 2.4
MAX_IDLE = 1800.0         # left untouched this long -> the rig goes back to normal

_clip = None
_phase = ""
_t0 = 0.0                 # the take's start (the song's clock)
_phase_at = 0.0
_pick = -1
_take = 0
_start_due = 0.0
_touched = 0.0
_snds = {}
_loading = set()
_ch = None


def clips():
    return [{"id": c["id"], "label": c["label"]} for c in CLIPS]


def _find(clip_id):
    return next((c for c in CLIPS if c["id"] == clip_id), None)


def _song_path(clip):
    return os.path.join(config.MUSIC_DIR, clip["song"])


def _preload(clip):
    """Decode the clip's song in the background, so START doesn't stall a frame loading an MP3."""
    path = _song_path(clip)
    if path in _snds or path in _loading:
        return

    def work():
        try:
            import pygame
            from audio import audio_engine
            snd = pygame.mixer.Sound(path)
            audio_engine.protect_sound(snd)
            _snds[path] = snd
        except Exception as e:
            print(f"[VIDEO CLIP] No song ({e}) -- the take runs without it.")
        finally:
            _loading.discard(path)
    _loading.add(path)
    threading.Thread(target=work, daemon=True, name="video-clip-song").start()


def _stop_song(fade_ms=600):
    global _ch
    if _ch is not None:
        try:
            _ch.fadeout(fade_ms) if fade_ms else _ch.stop()
        except Exception:
            pass
    _ch = None


def _touch():
    global _touched
    _touched = time.time()


def _set(phase, now=None):
    global _phase, _phase_at
    _phase, _phase_at = phase, (time.time() if now is None else now)
    _touch()


# ---- control (from drivers/pitch_demo.py and /api/pitch/*) -----------------------------------------------

def select(clip_id):
    """Load a clip: standby, dark, phones flip to its question."""
    global _clip
    clip = _find(clip_id)
    if clip is None:
        return {"ok": False, "reason": "No such clip."}
    _clip = clip
    _preload(clip)
    standby()
    print(f"[VIDEO CLIP] {clip['label']} loaded -- dark, waiting for START.")
    return {"ok": True}


def standby():
    """START OVER: dark, song stopped, every phone's pick cleared."""
    global _pick, _take, _start_due
    _stop_song()
    _pick, _start_due = -1, 0.0
    _take += 1
    _set("standby")
    return {"ok": True}


def start():
    global _ch, _t0, _pick, _start_due
    if _clip is None:
        return {"ok": False, "reason": "Pick a clip first."}
    _stop_song(0)
    snd = _snds.get(_song_path(_clip))
    if snd is None:
        _preload(_clip)
        print("[VIDEO CLIP] Song still loading -- the take starts without it.")
    _ch = snd.play() if snd is not None else None
    if _ch is not None:
        _ch.set_volume(_master())
    _pick, _start_due = -1, 0.0
    _t0 = time.time()
    _set("intro", _t0)
    print(f"[VIDEO CLIP] Take started ({_clip['label']}).")
    return {"ok": True}


def stop():
    """Leave video mode (the Pitch Demo take or EXIT)."""
    global _clip, _phase, _start_due
    _stop_song()
    _clip, _phase, _start_due = None, "", 0.0


def idle_too_long(now):
    return now - _touched > MAX_IDLE


def _master():
    return max(0.0, min(1.0, state.music_volume / 100.0))


def update(now, up):
    """Per frame (pitch_demo.update): a panel-button start that's due, the timed steps, the song's level."""
    global _start_due
    if not up or _clip is None:
        _stop_song()
        return
    if _start_due and now >= _start_due:
        _start_due = 0.0
        if _phase == "standby":
            start()
    if _phase == "intro" and now - _t0 >= _clip["ask_at"]:
        _set("ask", now)
    elif _phase == "answered" and now - _phase_at >= _clip["answer_hold"]:
        _set("q2", now)
    if _ch is not None:
        try:
            _ch.set_volume(_master())
        except Exception:
            pass


def shown(now):
    """How many choices are on panels 3-6 (they drop in one by one)."""
    if _phase == "ask":
        return min(4, 1 + int((now - _phase_at) / CHOICE_STEP))
    return 4 if _phase == "answered" else 0


def on_press(color, now):
    global _pick, _start_due
    if _clip is None:
        return
    _touch()
    if _phase == "standby":
        if not _start_due:
            _start_due = now + config.PITCH_DEMO_START_DELAY
            print(f"[VIDEO CLIP] {color} button -- the take starts in {config.PITCH_DEMO_START_DELAY:.1f}s.")
        return
    if _phase == "ask" and shown(now) >= len(_clip["choices"]):
        order = list(config.SIMON_HW_COLOR_ORDER)
        if color not in order or order.index(color) >= len(_clip["choices"]):
            return
        _pick = order.index(color)
        right = _pick == _clip["correct"]
        print(f"[VIDEO CLIP] Q1 answered {_clip['choices'][_pick]!r} ({'right' if right else 'wrong'}).")
        _sfx("dingSingle.wav" if right else "buzzShort.wav")
        _set("answered", now)
        return
    if _phase == "q2" and now - _phase_at >= Q2_MIN:
        print("[VIDEO CLIP] Reveal.")
        _sfx(config.PITCH_DEMO_BUZZER)
        try:
            from drivers import accent_engine
            accent_engine.flash(255, 255, 255, 0.35)
        except Exception:
            pass
        _set("reveal", now)
        return
    if _phase == "reveal" and now - _phase_at >= REVEAL_RESET_AFTER:
        print("[VIDEO CLIP] Start over (panel button).")
        standby()


def _sfx(name):
    try:
        from audio.audio_engine import load_sound, play_processed_sound
        play_processed_sound(load_sound(config.resource_path("audio", "sound_effects", name)), volume=1.0)
    except Exception as e:
        print(f"[VIDEO CLIP] sound {name} failed: {e}")


# ---- what the web pages see -------------------------------------------------------------------------------

def status():
    if _clip is None:
        return None
    now = time.time()
    return {"id": _clip["id"], "label": _clip["label"], "phase": _phase,
            "el": round(now - _t0, 1) if _phase not in ("standby", "") else 0.0,
            "starting": bool(_start_due), "pick": _pick, "correct": _clip["correct"],
            "choices": _clip["choices"], "button": _button_for(_clip["correct"]),
            "ready": _snds.get(_song_path(_clip)) is not None}


def _button_for(i):
    order = list(config.SIMON_HW_COLOR_ORDER)
    return order[i] if 0 <= i < len(order) else ""


def phone():
    """The question every player phone shows while the clip is up (web/remote_server.py)."""
    if _clip is None:
        return None
    return {"clip": _clip["id"], "take": _take, "question": _clip["phone_q"], "choices": _clip["phone_choices"]}


def board(now):
    """For graphics/matrix_canvas.py::_render_video_clip."""
    if _clip is None:
        return None
    return {"clip": _clip, "phase": _phase, "since": now - _phase_at, "pick": _pick, "shown": shown(now)}


# ---- the looks (pitch_demo's look functions hand over here in video mode) ---------------------------------

GOLD = (255, 150, 20)
GREEN = (0, 255, 40)
RED = (255, 0, 0)


def _flash(now, length=0.9):
    """1 at a step's start, decaying -- the answer / reveal hit."""
    d = now - _phase_at
    if d < 0 or d >= length:
        return 0.0
    return 1.0 if d < 0.1 else math.exp(-(d - 0.1) * 4.0)


def _right():
    return _clip is not None and _pick == _clip["correct"]


def marquee_rgb(i, n, now):
    s = now - _phase_at
    if _phase == "intro":
        lit = (now - _t0) / max(0.5, _clip["ask_at"] - 0.2) * n
        return GOLD if i < int(lit) else ((255, 255, 200) if i == int(lit) else (0, 0, 0))
    if _phase == "ask":
        on = (i + int(s / 0.15)) % 3 != 0
        return GOLD if on else (40, 22, 3)
    if _phase == "answered":
        c = GREEN if _right() else RED
        if s < 1.2:
            return c if int(s * 8) % 2 == 0 else (0, 0, 0)
        return tuple(int(v * 0.6) for v in c)
    if _phase == "q2":
        return (60, 35, 5)
    if _phase == "reveal":
        f = _flash(now)
        if f:
            return (255 * f, 255 * f, 255 * f)
        on = (i + int(s / 0.1)) % 4 < 2
        return (255, 40, 0) if on else (255, 170, 40)
    return (0, 0, 0)


def dmx_rgb(pos, now):
    """(dimmer, r, g, b, white, amber) for an uplight at room position pos (0..1)."""
    s = now - _phase_at
    if _phase == "intro":
        k = min(1.0, (now - _t0) / max(0.5, _clip["ask_at"]))
        return (int(200 * k), 255, 90, 0, 0, 120)
    if _phase == "ask":
        wave = 0.75 + 0.25 * math.sin(s * 2.4 - pos * 4.0)
        return (int(220 * wave), 70, 0, 255, 0, 0)
    if _phase == "answered":
        f = _flash(now, 1.2)
        if f:
            v = int(255 * f)
            return (255, v, v, v, v, 0)
        return (220, 0, 255, 40, 0, 0) if _right() else (220, 255, 0, 0, 0, 0)
    if _phase == "q2":
        return (60, 0, 20, 255, 0, 0)
    if _phase == "reveal":
        f = _flash(now)
        if f:
            v = int(255 * f)
            return (max(v, 60), v, v, v, v, 0)
        k = int(s / 0.35 + pos * 3) % 2
        return (255, 255, 0, 0, 0, 0) if k else (255, 255, 120, 0, 0, 255)
    return (0, 0, 0, 0, 0, 0)


def outline_look(now):
    """(fx, r, g, b, sx) for the outline strip."""
    if _phase == "intro":
        return (config.ACCENT_FX_SOLID, 255, 120, 10, 128)
    if _phase == "ask":
        return (config.ACCENT_FX_CHASE, 90, 0, 255, 200)
    if _phase == "answered":
        r, g, b = GREEN if _right() else RED
        return (config.ACCENT_FX_SOLID, r, g, b, 128)
    if _phase == "q2":
        return (config.ACCENT_FX_SOLID, 0, 10, 90, 128)
    if _phase == "reveal":
        return (config.ACCENT_FX_CHASE, 255, 30, 0, 240)
    return (config.ACCENT_FX_SOLID, 0, 0, 0, 128)


def button_leds(now):
    """(green, red, yellow, blue): the choices' buttons lit while Q1 is open; all blinking while the
    reveal waits for its button; the right one lit on the result."""
    order = list(config.SIMON_HW_COLOR_ORDER)
    if _phase == "ask":
        k = shown(now)
        return tuple(i < k for i in range(len(order)))
    if _phase == "answered":
        on = int((now - _phase_at) * 6) % 2 == 0
        return tuple(i == _clip["correct"] and on for i in range(len(order)))
    if _phase == "q2" and now - _phase_at >= Q2_MIN:
        blink = int(now * 4) % 2 == 0
        return tuple(blink for _ in order)
    return tuple(False for _ in order)
