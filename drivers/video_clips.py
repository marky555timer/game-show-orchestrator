"""drivers/video_clips.py
Video clips (2026-12-17, operator): a "video shoot mode" inside the Pitch Demo (/pitch) for filming short
trivia videos -- a tool for the camera, not a show feature. Each clip in CLIPS is one button on /pitch.

A clip runs as steps, each a pure function of time like drivers/pitch_demo.py:

  standby   everything dark; START on /pitch (or any panel button, a second later) runs the take
  intro     the clip's song plays from the top; the bulbs come on one by one
  ask       Q1 on the board: the question on panels 1+2, the four choices dropping onto panels 3-6 in turn
            (green / red / yellow / blue, as in the show); the host answers on a panel button
  answered  right or wrong on the board (the right answer lit, the others dropped)
  q2        "But wait!", then Q2 as a True/False question: YES (green) / NO (red) on panels 3+4 -- the phones
            have it the whole time
  reveal    the host answers Q2 on green or red: the reveal ("NEVER!") and the list under it, held until
            START OVER

The phones: while a clip is up, every player phone at /play (joined or not) skips the lobby and shows the
clip's phone question in the normal answer view, with no timer, so it stays put for the camera and a
screenshot. START OVER (or any panel button on the reveal) puts everything back to standby for the next take
and clears every phone's pick.

Pitch Demo owns the outputs (every hook asks pitch_demo.active() first); while a clip is up pitch_demo's
mode is "video" and its looks hand over to the functions here.
"""
import os
import threading
import time

import config
from state import state

def _short(n, label, song, q1, choices, who, q2_board, yes, phone_q, reveal, pages, ask_at=2.0):
    """One "Shocking answers" short (2026-12-17, operator's doc "Triviacade shorts: Shocking answers
    series"): Q1 on the board (choice 0 right, as in the doc), "But wait!", then Q2 as a YES / NO question
    (operator: four choices past the first question was awkward to ask) on the board and the phones, the
    reveal headline and its pages (two short lines each, one per row of panels)."""
    return {"id": f"v{n}", "label": label, "song": song, "ask_at": ask_at,
            "board_q": q1, "choices": choices, "correct": 0,
            "right_text": "Correct!", "wrong_text": f"It's {who}!", "answer_hold": 3.5,
            "but_wait": "But wait!", "board_q2": q2_board, "q2_choices": ["YES", "NO"],
            "q2_correct": 0 if yes else 1, "phone_q": phone_q, "phone_choices": ["YES", "NO"],
            "reveal": reveal, "reveal_pages": pages}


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
        # Q2 (2026-12-17 rework, operator): a True/False-style question -- YES on green, NO on red, as in
        # the show; the same words on the board and the phones
        "but_wait": "But wait!",              # the board's tease before Q2 (BUT_WAIT seconds)
        "board_q2": ["Did they ever", "have a #1?"],
        "q2_choices": ["YES", "NO"],
        "q2_correct": 1,
        "phone_q": "Did they ever have a #1?",
        "phone_choices": ["YES", "NO"],
        "reveal": "NEVER!",
        "reveal_sub": ["Five #2s,", "zero #1s!"],
        "reveal_list": [("Proud Mary", 1969), ("Bad Moon Rising", 1969), ("Green River", 1969),
                        ("Travelin' Band", 1970), ("Lookin' Out My Back Door", 1970)],
    },
    _short(2, "Video 2: Hendrix", "Jimi Hendrix - Purple Haze.mp3",
           ["Who played", "Purple Haze?"], ["Hendrix", "Cream", "Doors", "Santana"], "Hendrix",
           ["More than one", "Top 40 hit?"], False,
           "Did Jimi Hendrix have more than one Top 40 hit in America?",
           "ONE!", [["All Along the", "Watchtower"], ["#20", "in 1968"], ["And Bob Dylan", "wrote it!"]]),
    _short(3, "Video 3: Queen", "Queen - Bohemian Rhapsody.mp3",
           ["Name the band", "Bohemian Rhapsody"], ["Queen", "Journey", "Boston", "Styx"], "Queen",
           ["Did it ever hit", "#1 in America?"], False,
           "Did “Bohemian Rhapsody” ever hit #1 in America?",
           "NEVER!", [["#9 in 1976", "#2 in 1992"], ["thanks to", "Wayne's World!"]]),
    _short(4, "Video 4: Bob Marley", "Bob Marley & The Wailers - Three Little Birds.mp3",
           ["Three Little", "Birds: who?"], ["Marley", "Cliff", "Tosh", "UB40"], "Marley",
           ["Any US", "Top 40 hits?"], False,
           "Did Bob Marley ever have a Top 40 hit in America?",
           "NONE!", [["His best:", "#51"], ["But Clapton", "took his song"], ["I Shot the", "Sheriff to #1!"]]),
    _short(5, "Video 5: Bangles", "",
           ["Name the band", "Manic Monday"], ["Bangles", "Go-Gos", "Heart", "Bananarama"], "Bangles",
           ["Did they WRITE", "Manic Monday?"], False,
           "Did the Bangles write “Manic Monday”?",
           "PRINCE!", [["Under a fake", "name!"], ["Stuck at #2", "behind his"], ["own song", "Kiss!"]]),
    _short(6, "Video 6: Whitney", "01 I Will Always Love You.mp3",
           ["#1 in 1992:", "I Will Always Love You"], ["Whitney", "Mariah", "Celine", "Toni"], "Whitney",
           ["Did Elvis", "record it?"], False,
           "Did Elvis ever record “I Will Always Love You”?",
           "NO!", [["Dolly Parton", "wrote it"], ["and told", "Elvis no!"], ["His manager", "wanted half"]]),
    _short(7, "Video 7: Springsteen", "Bruce Springsteen - Born in the U.S.A..mp3",
           ["Who sang Born", "in the U.S.A.?"], ["Bruce", "Mellencamp", "Seger", "Petty"], "Bruce",
           ["Did he ever", "have a #1?"], False,
           "Has Bruce Springsteen ever had a #1 hit as a singer?",
           "NEVER!", [["His best:", "#2"], ["But he WROTE", "a #1:"], ["Blinded by", "the Light!"]]),
    _short(8, "Video 8: Louie Louie", "The Kingsmen - Louie Louie.mp3",
           ["Name the band", "Louie Louie"], ["Kingsmen", "Beach Boys", "Monkees", "Animals"], "Kingsmen",
           ["Did the FBI", "probe it?"], True,
           "Did the FBI investigate “Louie Louie”?",
           "YES!", [["An obscenity", "probe, 1964"], ["Verdict:", "nobody could"], ["understand", "the words!"]]),
    _short(9, "Video 9: Skynyrd", "Lynyrd Skynyrd - Sweet Home Alabama.mp3",
           ["Sweet Home", "Alabama: who?"], ["Skynyrd", "Allmans", "ZZ Top", "Daniels"], "Skynyrd",
           ["Named after", "a teacher?"], True,
           "Is Lynyrd Skynyrd named after one of their teachers?",
           "YES!", [["Gym teacher", "Leonard"], ["Skinner hated", "long hair!"]]),
    _short(10, "Video 10: Journey", "02 Don't Stop Believin' (2024 Remaster).mp3",
           ["Name the band", "Don't Stop Believin'"], ["Journey", "Foreigner", "REO", "Boston"], "Journey",
           ["Did they ever", "have a #1?"], False,
           "Did Journey ever have a #1 hit?",
           "NEVER!", [["Don't Stop", "Believin': #9"], ["Their best:", "Open Arms #2"]]),
    _short(11, "Video 11: Elvis", "Elvis Presley - Hound Dog.mp3",
           ["Who sang", "Hound Dog?"], ["Elvis", "Lewis", "Berry", "Richard"], "Elvis",
           ["Did Elvis play", "in Europe?"], False,
           "Did Elvis ever play a concert in Europe?",
           "NEVER!", [["Never outside", "N. America"], ["Only Canada,", "1957"]]),
    _short(12, "Bonus: Hang On Sloopy", "The McCoys - Hang On Sloopy.mp3",
           ["Who sang Hang", "On Sloopy?"], ["McCoys", "Kinks", "Turtles", "Box Tops"], "McCoys",
           ["A state's", "official song?"], True,
           "Is “Hang On Sloopy” a state's official rock song?",
           "OHIO!", [["Its official", "rock song"], ["since 1985", "O-H!"]]),
]

CHOICE_STEP = 0.45        # the choices drop onto panels 3-6 this far apart
SPOT_LEAD = 0.8           # the host's spotlight (DMX 145) comes on this long before "But wait!"
BUT_WAIT = 1.5            # q2: "But wait!" this long, then the question and YES / NO drop in
REVEAL_RESET_AFTER = 3.0  # on the reveal, a panel button after this long = START OVER
SUB_AT = 1.5              # reveal: the flash, then the sub lines...
LIST_AT = 4.0             # ...then the list, one entry every LIST_STEP
LIST_STEP = 2.4
PAGE_STEP = 3.5           # reveal pages (the "Shocking answers" shorts): one every PAGE_STEP, after SUB_AT
MAX_IDLE = 1800.0         # left untouched this long -> the rig goes back to normal

_clip = None
_phase = ""
_t0 = 0.0                 # the take's start (the song's clock)
_phase_at = 0.0
_pick = -1
_pick2 = -1              # Q2's YES / NO pick
_take = 0
_start_due = 0.0
_touched = 0.0
_spot_on = False          # this clip turned the host's spotlight on
_snds = {}
_loading = set()
_ch = None


def clips():
    return [{"id": c["id"], "label": c["label"]} for c in CLIPS]


def _find(clip_id):
    return next((c for c in CLIPS if c["id"] == clip_id), None)


CLIP_SONG_DIR = config.resource_path("audio", "video_clips")   # clip-only songs, not in the show library


def _song_path(clip):
    """The clip's song: the music library first, then audio/video_clips (songs only these videos use,
    levelled to the library's -11.5 LUFS). "" = no song yet -- the take runs silent."""
    if not clip.get("song"):
        return ""
    for d in (config.MUSIC_DIR, CLIP_SONG_DIR):
        p = os.path.join(d, clip["song"])
        if os.path.exists(p):
            return p
    return ""


def _preload(clip):
    """Decode the clip's song in the background, so START doesn't stall a frame loading an MP3."""
    path = _song_path(clip)
    if not path or path in _snds or path in _loading:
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


def _spot(on, why):
    """The host's spotlight (DMX 145, drivers/host_spot_engine.py) -- 2026-12-17, operator: on a moment
    before "But wait!", off whenever the take has to be redone."""
    global _spot_on
    if on == _spot_on:
        return
    _spot_on = on
    try:
        from drivers import host_spot_engine
        host_spot_engine.set_on(on, "video clip: " + why)
    except Exception as e:
        print(f"[VIDEO CLIP] spotlight failed: {e}")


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
    global _pick, _pick2, _take, _start_due
    _stop_song()
    _spot(False, "start over")
    _pick, _pick2, _start_due = -1, -1, 0.0
    _take += 1
    _set("standby")
    return {"ok": True}


def start():
    global _ch, _t0, _pick, _pick2, _start_due
    if _clip is None:
        return {"ok": False, "reason": "Pick a clip first."}
    _stop_song(0)
    _spot(False, "new take")
    snd = _snds.get(_song_path(_clip))
    if snd is None and _song_path(_clip):
        _preload(_clip)
        print("[VIDEO CLIP] Song still loading -- the take starts without it.")
    _ch = snd.play() if snd is not None else None
    if _ch is not None:
        _ch.set_volume(_master())
    _pick, _pick2, _start_due = -1, -1, 0.0
    _t0 = time.time()
    _set("intro", _t0)
    print(f"[VIDEO CLIP] Take started ({_clip['label']}).")
    return {"ok": True}


def stop():
    """Leave video mode (the Pitch Demo take or EXIT)."""
    global _clip, _phase, _start_due
    _stop_song()
    _spot(False, "left the clip")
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
        _spot(False, "demo stopped")
        return
    if _start_due and now >= _start_due:
        _start_due = 0.0
        if _phase == "standby":
            start()
    if _phase == "intro" and now - _t0 >= _clip["ask_at"]:
        _set("ask", now)
    elif _phase == "answered" and now - _phase_at >= _clip["answer_hold"]:
        _set("q2", now)
    if _phase == "answered" and now - _phase_at >= _clip["answer_hold"] - SPOT_LEAD:
        _spot(True, "the host's moment before But wait!")
    if _ch is not None:
        try:
            _ch.set_volume(_master())
        except Exception:
            pass


def shown(now):
    """How many choices are on panels 3-6 (they drop in one by one)."""
    if _phase == "ask":
        return min(4, 1 + int((now - _phase_at) / CHOICE_STEP))
    if _phase == "q2":
        s = now - _phase_at - BUT_WAIT
        return 0 if s < 0 else min(len(_clip["q2_choices"]), 1 + int(s / CHOICE_STEP))
    return 4 if _phase == "answered" else 0


def on_press(color, now):
    global _pick, _pick2, _start_due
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
    if _phase == "q2" and shown(now) >= len(_clip["q2_choices"]):
        order = list(config.SIMON_HW_COLOR_ORDER)
        if color not in order or order.index(color) >= len(_clip["q2_choices"]):
            return                       # True/False: only green and red
        _pick2 = order.index(color)
        print(f"[VIDEO CLIP] Reveal (Q2 answered {_clip['q2_choices'][_pick2]!r}).")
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
            "ready": _snds.get(_song_path(_clip)) is not None, "has_song": bool(_song_path(_clip))}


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
    return {"clip": _clip, "phase": _phase, "since": now - _phase_at, "pick": _pick, "pick2": _pick2,
            "shown": shown(now)}


# ---- the looks (pitch_demo's look functions hand over here in video mode) ---------------------------------
# 2026-12-17 rework (operator): the standard trivia look and no other lights -- the marquee lights each
# answer panel's own segment in its button colour (drivers/wled_engine.py::_apply_video_clip), the uplights
# and the outline strip stay dark; the reveal is the white chase round the OUTSIDE of the board only.


def dmx_rgb(pos, now):
    return (0, 0, 0, 0, 0, 0)


def outline_look(now):
    return (config.ACCENT_FX_SOLID, 0, 0, 0, 128)


def marquee_rgb(i, n, now):
    return (0, 0, 0)          # not used: drivers/wled_engine.py draws the clip by segment


def button_leds(now):
    """(green, red, yellow, blue): the choices' buttons lit as they appear; the right one blinking on
    the result; Q2 lights only green and red (YES / NO)."""
    order = list(config.SIMON_HW_COLOR_ORDER)
    k = shown(now)
    if _phase in ("ask", "q2"):
        return tuple(i < k for i in range(len(order)))
    if _phase == "answered":
        on = int((now - _phase_at) * 6) % 2 == 0
        return tuple(i == _clip["correct"] and on for i in range(len(order)))
    return tuple(False for _ in order)
