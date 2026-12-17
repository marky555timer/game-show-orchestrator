"""drivers/pitch_demo.py
Pitch Demo (2026-12-15, operator): one trigger from the phone runs a 30-second timed show for the camera.

It plays audio/gameMusic/pitchDemo.wav (132.3 BPM, 44.5 s) from the top, and every step sits on its beat
grid (beat 0.4536 s, first beat 0.388 s -- measured 2026-12-15 from the file's attacks):

  0     everything off (the song's opening hit, then a pad)
  2.66  the band comes in: the marquee bulbs come on one by one (strip order), then chase in 8ths
  7.65  phrase 2: the LED panels scroll "TRIVIACADE!" then (10.37) "TRIVIA NITE."
  13.09 a colour sweep crosses the room's DMX uplights, a new colour every 2 beats (and the outline strip)
  16.72 a low look for the host's line, the host's spotlight (DMX 145) fades up; ONE panel button (config.PITCH_DEMO_BUTTON) is
        armed and blinks -- slam it: every light flashes white, the buzzer sounds, the spotlight goes out
  25.79 everything holds bright on the TRIVIACADE logo -- until RESET or EXIT (the song plays out and fades)

Modes: "video" (2026-12-17: a video clip is up, drivers/video_clips.py runs it), "idle" (the rig runs as normal), "standby" (everything dark at the 0 s look, waiting for START --
where RESET leaves it for the next take) and "running". Only from Setup or a loaded show's BLACK hold
(no show playing); the admin BLACKOUT still beats it. While it runs, the panel buttons do nothing else.

Each output draws its own part from el() -- the same "pure function of time" shape as drivers/oz_story.py:
the marquee (wled_engine._apply_pitch_demo), the LED panels (matrix_canvas._render_pitch_demo), the DMX
uplights (lighting_engine._render_pitch_demo_dmx), the outline strip (accent_engine._target_look) and the
button LEDs (gamepad._sync_panel_leds). The host's spotlight stays on the gamepad.
"""
import math
import time

import config
from drivers import video_clips
from state import state

BEAT = 0.4536          # 132.3 BPM
GRID0 = 0.388          # the first beat of pitchDemo.wav


def _b(n):
    return GRID0 + n * BEAT


T_CHASE = _b(5)        # 2.66  the band comes in
T_PANELS = _b(16)      # 7.65  phrase 2
T_MSG2 = _b(22)        # 10.37
T_SWEEP = _b(28)       # 13.09
T_HOST = _b(36)        # 16.72
T_LOGO = _b(56)        # 25.79
T_END = _b(64)         # 29.42
SLAM_SECONDS = 1.2

_mode = "idle"
_started_at = 0.0
_slam_at = 0.0
_standby_at = 0.0
_snd = None
_ch = None
_spot = 0             # this take's host spotlight: 0 not yet, 1 faded up, 2 taken out
_start_due = 0.0       # a panel button in standby starts the take this long later (hand out of the shot)


def _sound():
    global _snd
    if _snd is None:
        try:
            import pygame
            from audio import audio_engine
            _snd = pygame.mixer.Sound(config.PITCH_DEMO_SONG)
            audio_engine.protect_sound(_snd)     # audio_engine.stop_previous_audio() leaves it alone
        except Exception as e:
            print(f"[PITCH DEMO] No song ({e}) -- the lights run on their own.")
    return _snd


def _stop_song(fade_ms=400):
    global _ch
    if _ch is not None:
        try:
            _ch.fadeout(fade_ms) if fade_ms else _ch.stop()
        except Exception:
            pass
    _ch = None


def _master():
    return max(0.0, min(1.0, state.music_volume / 100.0))


def song_level(now):
    """Full throughout (2026-12-15, operator: no ducking -- the mixer blends the host's mic with the song)."""
    return 1.0


def update(now):
    """Per frame (from drivers/lighting_engine.py::update): a panel-button start that's due, the song's
    level, and the song stops with the demo."""
    global _start_due
    if _mode == "video":
        _host_spot(now)
        video_clips.update(now, active())
        return
    video_clips.update(now, False)
    if _start_due:
        if _mode != "standby" or not active():
            _start_due = 0.0
        elif now >= _start_due:
            _start_due = 0.0
            start()
    _host_spot(now)
    if _ch is None:
        return
    if _mode != "running" or not active():
        _stop_song()
        return
    try:
        _ch.set_volume(_master() * song_level(now))
    except Exception:
        pass


def _host_spot(now):
    """The host's spotlight (DMX 145, drivers/host_spot_engine.py) fades up for the host's line at
    T_HOST and out on the slam -- or at the logo if nobody slams (2026-12-15, operator)."""
    global _spot
    from drivers import host_spot_engine
    if _mode != "running" or not active():
        if _spot == 1:
            host_spot_engine.set_on(False, "pitch demo stopped")
        _spot = 0
        return
    e = el(now)
    if _spot == 0 and e >= T_HOST:
        host_spot_engine.set_on(True, "pitch demo: the host's line")
        _spot = 1
    elif _spot == 1 and (_slam_at or e >= T_LOGO):
        host_spot_engine.set_on(False, "pitch demo: " + ("the slam" if _slam_at else "the logo"))
        _spot = 2


def beat_pulse(now, every=1):
    """1 on each beat (or every `every` beats), decaying fast -- for lights that pump with the song."""
    e = el(now)
    if e < GRID0:
        return 0.0
    x = ((e - GRID0) / BEAT) % every
    return math.exp(-x * BEAT * 9.0)


def _phase_ok():
    if state.show_phase in ("setup", "dark"):
        from drivers import sfx_engine
        sfx_engine.stop_startup_sound("Pitch Demo")   # every Pitch Demo action passes here first
        return True
    return False


def start():
    global _mode, _started_at, _slam_at
    if not _phase_ok():
        return {"ok": False, "reason": "A show is running -- stop it first (the demo runs from Setup)."}
    global _ch
    video_clips.stop()
    _stop_song(0)
    snd = _sound()
    _ch = snd.play() if snd is not None else None
    if _ch is not None:
        _ch.set_volume(_master())
    global _spot
    if _spot == 1:
        from drivers import host_spot_engine
        host_spot_engine.set_on(False, "pitch demo restarted")
    _spot = 0
    _mode, _started_at, _slam_at = "running", time.time(), 0.0     # the song's clock: started with it
    print(f"[PITCH DEMO] Take started{'' if _ch is not None else ' (no song)'}.")
    return {"ok": True}


def reset():
    """Back to the 0 s look (all dark), ready for the next take."""
    global _mode, _slam_at, _standby_at
    if not _phase_ok():
        return {"ok": False, "reason": "A show is running -- stop it first (the demo runs from Setup)."}
    global _start_due
    video_clips.stop()
    _stop_song()
    _start_due = 0.0
    _mode, _slam_at, _standby_at = "standby", 0.0, time.time()
    _sound()               # loaded now, so a panel-button start isn't held up loading the song
    print("[PITCH DEMO] Reset -- dark, waiting for START.")
    return {"ok": True}


def exit_demo():
    global _mode
    video_clips.stop()
    _stop_song()
    _mode = "idle"
    print("[PITCH DEMO] Exit -- the rig is back to normal.")
    return {"ok": True}


def video(clip_id):
    """A video clip (drivers/video_clips.py, 2026-12-17): video mode, the clip loaded, dark & ready."""
    global _mode, _start_due, _standby_at
    if not _phase_ok():
        return {"ok": False, "reason": "A show is running -- stop it first (the demo runs from Setup)."}
    _stop_song()
    _start_due = 0.0
    r = video_clips.select(clip_id)
    if r.get("ok"):
        _mode, _standby_at = "video", time.time()
    return r


def video_start():
    if _mode != "video" or not active():
        return {"ok": False, "reason": "Pick a video clip first."}
    return video_clips.start()


def video_over():
    if _mode != "video" or not active():
        return {"ok": False, "reason": "Pick a video clip first."}
    return video_clips.standby()


def video_phone():
    """The clip's phone question while video mode is up, else None (web/remote_server.py)."""
    return video_clips.phone() if _mode == "video" and active() else None


def active():
    global _mode
    if _mode == "idle":
        return False
    if not _phase_ok():
        _mode = "idle"          # a show started: the demo steps aside
        return False
    now = time.time()
    since = now - (_started_at if _mode == "running" else _standby_at)
    if _mode == "video" and not video_clips.idle_too_long(now):
        since = 0.0
    if since > config.PITCH_DEMO_MAX_HOLD_SECONDS:
        print("[PITCH DEMO] Left untouched -- back to normal.")
        _mode = "idle"
        return False
    return not state.blackout_active


def el(now=None):
    """Seconds into the take; 0 in standby."""
    if _mode != "running":
        return 0.0
    return max(0.0, (time.time() if now is None else now) - _started_at)


def status():
    e = el()
    return {"mode": _mode, "el": round(e, 1), "slammed": bool(_slam_at),
            "armed": armed(), "button": config.PITCH_DEMO_BUTTON,
            "starting": bool(_start_due),
            "step": _step_name(e) if _mode == "running" else ("waiting for START" if _mode == "standby" else ""),
            "clips": video_clips.clips(), "clip": video_clips.status() if _mode == "video" else None}


def _step_name(e):
    for t, name in ((T_LOGO, "logo hold"), (T_HOST, "host line + button"), (T_SWEEP, "colour sweep"),
                    (T_PANELS, "panel scroll"), (T_CHASE, "marquee chase")):
        if e >= t:
            return name
    return "all off"


def armed(now=None):
    e = el(now)
    return _mode == "running" and not _slam_at and T_HOST <= e < T_LOGO


def on_press(color, now):
    """Panel button presses while the demo is up (2026-12-15, operator: "I can't switch tasks fast enough
    on my phone to begin recording on cue"): in standby ANY button starts the take
    config.PITCH_DEMO_START_DELAY seconds later; on the logo hold any button resets to standby for the next
    take; during the host's line only the armed button does anything (the slam)."""
    global _slam_at, _start_due
    if _mode == "video":
        video_clips.on_press(color, now)
        return
    if _mode == "standby":
        if not _start_due:
            _start_due = now + config.PITCH_DEMO_START_DELAY
            print(f"[PITCH DEMO] {color} button -- the take starts in {config.PITCH_DEMO_START_DELAY:.1f}s.")
        return
    if _mode == "running" and el(now) >= T_LOGO + 1.0:
        reset()
        return
    if not armed(now) or color != config.PITCH_DEMO_BUTTON:
        return
    _slam_at = now
    print(f"[PITCH DEMO] SLAM ({color}) at {el(now):.1f}s.")
    try:
        from audio.audio_engine import load_sound, play_processed_sound
        play_processed_sound(load_sound(config.resource_path("audio", "sound_effects", config.PITCH_DEMO_BUZZER)),
                             volume=1.0)
    except Exception as e:
        print(f"[PITCH DEMO] buzzer failed: {e}")
    try:
        from drivers import accent_engine
        accent_engine.flash(255, 255, 255, 0.35)
    except Exception:
        pass


def slam(now):
    """0..1 strength of the slam flash right now (1 at the hit, decaying)."""
    if not _slam_at:
        return 0.0
    d = now - _slam_at
    if d < 0 or d >= SLAM_SECONDS:
        return 0.0
    return 1.0 if d < 0.12 else math.exp(-(d - 0.12) * 3.5)


# ---- the looks ---------------------------------------------------------------------------------------

GOLD = (255, 150, 20)
SWEEP_COLORS = [(255, 0, 0), (255, 140, 0), (0, 200, 255), (180, 0, 255), (0, 255, 60)]


def marquee_rgb(i, n, now):
    """Bulb i of n (strip order) -> (r, g, b) 0..255."""
    if _mode == "video":
        return video_clips.marquee_rgb(i, n, now)
    e = el(now)
    s = slam(now)
    if s:
        return (255 * s + GOLD[0] * 0.3 * (1 - s), 255 * s + GOLD[1] * 0.3 * (1 - s), 255 * s)
    if e < T_CHASE:
        return (0, 0, 0)
    p = 0.7 + 0.3 * beat_pulse(now)      # lit bulbs pump on every beat
    if e < T_PANELS:
        lit = (e - T_CHASE) / (T_PANELS - T_CHASE - BEAT) * n
        if i < int(lit):
            return (GOLD[0] * p, GOLD[1] * p, GOLD[2] * p)
        if i == int(lit):
            return (255, 255, 200)       # the bulb just coming on, a touch hotter
        return (0, 0, 0)
    if e < T_HOST:
        step = int((e - T_PANELS) / (BEAT / 2))   # theater chase, one step per 8th note
        on = (i + step) % 3 != 0
        return (GOLD[0] * p, GOLD[1] * p, GOLD[2] * p) if on else (40, 22, 3)
    if e < T_LOGO:
        return (80, 47, 6)               # low and steady under the host's line
    return (255, 200, 90)                # logo: full and bright


def dmx_rgb(pos, now):
    """An uplight at room position pos (0..1, first to last in the sweep) -> (dimmer, r, g, b, white, amber)."""
    if _mode == "video":
        return video_clips.dmx_rgb(pos, now)
    e = el(now)
    s = slam(now)
    if s:
        v = int(255 * s)
        return (max(v, 60), v, v, v, v, 0)
    if e < T_SWEEP:
        return (0, 0, 0, 0, 0, 0)
    if e < T_HOST:
        wave = (e - T_SWEEP) / (config.PITCH_DEMO_SWEEP_BEATS * BEAT) - pos
        if wave < 0:
            return (0, 0, 0, 0, 0, 0)
        r, g, b = SWEEP_COLORS[int(wave) % len(SWEEP_COLORS)]
        edge = min(1.0, (wave % 1.0) / 0.15)   # each colour snaps in fast behind the front
        return (int(255 * edge), r, g, b, 0, 0)
    if e < T_LOGO:
        return (70, 0, 20, 255, 0, 0)          # deep blue wash for the host's line
    return (255, 255, 200, 120, 255, 140)      # logo: everything bright and warm


def outline_look(now):
    """(fx, r, g, b, sx) for the outline strip."""
    if _mode == "video":
        return video_clips.outline_look(now)
    e = el(now)
    if e < T_SWEEP:
        return (config.ACCENT_FX_SOLID, 0, 0, 0, 128)
    if e < T_HOST:
        k = int((e - T_SWEEP) / (config.PITCH_DEMO_SWEEP_BEATS * BEAT)) % len(SWEEP_COLORS)
        r, g, b = SWEEP_COLORS[k]
        return (config.ACCENT_FX_CHASE, r, g, b, 220)
    if e < T_LOGO:
        return (config.ACCENT_FX_SOLID, 0, 10, 90, 128)
    return (config.ACCENT_FX_SOLID, 255, 190, 80, 128)


def button_leds(now):
    """(green, red, yellow, blue) on/off for the panel button LEDs."""
    if _mode == "video":
        return video_clips.button_leds(now)
    order = list(config.SIMON_HW_COLOR_ORDER)
    e = el(now)
    if slam(now):
        on = int((now - _slam_at) * 8) % 2 == 0
        return tuple(on for _ in order)
    if armed(now):
        blink = int(now * 5) % 2 == 0
        return tuple(c == config.PITCH_DEMO_BUTTON and blink for c in order)
    if _mode == "running" and e >= T_LOGO:
        return tuple(True for _ in order)
    return tuple(False for _ in order)
