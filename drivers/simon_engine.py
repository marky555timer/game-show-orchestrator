import json
import math
import os
import random
import time

import config
from state import state
from drivers import simon_hardware
from drivers import midi_driver
from drivers import relay_engine
from drivers import honk_engine
from drivers import strobe_engine
from drivers import sfx_engine
from drivers import simon_intro_show
from audio.audio_engine import (
    simon_sounds, simon_intro_sound, play_processed_sound, raw_buzzer, pick_random_applause,
)

# ==========================================
# MILTON BRADLEY "SIMON" MINI-GAME
# ==========================================
# Two entry points share this one simulation:
#   - enter_simon(): DJ-mode secret combo (config.SIMON_ENTRY_BUTTONS,
#     inputs/gamepad.py) -- unchanged "Easter egg" shape, starts playback
#     immediately, and still auto-restarts a fresh round after a miss.
#   - enter_simon_hardware(): the green physical arcade button specifically
#     (config.SIMON_HW_BUTTON_PINS, polled by poll_hardware() below --
#     2026-09-17: a single, unambiguous entry point; red is a manual
#     "next song" instead, see poll_hardware()) -- runs the "It's Simon!"
#     intro first (see _update_intro()), and a miss
#     ends the game/returns to DJ mode instead of auto-restarting, matching
#     a real cabinet's "game over, press a button to play again" shape.
# state.simon_source records which path is live so update()'s "fail" phase
# knows which of those two endings to take.
#
# Rendering lives in graphics/matrix_canvas.py::_render_simon (matrix
# panels 3-6 + top-strip banner) and drivers/wled_engine.py::_apply_simon
# (marquee outline colors) -- both driven straight off state.simon_active_pad
# and state.simon_phase, same "engine owns state, renderers paint the
# current snapshot" split every other mode in this project already uses.
# Physical LEDs (drivers/simon_hardware.py) are driven directly from here
# instead, since they're this engine's own hardware, not a renderer's.

_PADS = 4
# Simon's own sound effects (pad tones, intro jingle, wrong-answer buzzer)
# play on the auxiliary USB sound card via drivers/sfx_engine.py, NOT the
# main pygame mixer -- the DJ music keeps playing untouched on the main
# output the whole game (no ducking). On a machine without aplay (Windows
# dev) they fall back to the pygame mixer so the game still makes noise.
_PAD_WAVS = [config.resource_path("audio", "Simon", f"{c}.wav") for c in ("green", "red", "yellow", "blue")]
_BUZZER_WAV = config.resource_path("audio", "sound_effects", "buzzer.wav")
_INTRO_WAV = config.SIMON_INTRO_SOUND_PATH
_held_on_aux = False
_intro_on_aux = False
_last_update_at = None
_intro_channel = None  # Channel simon_intro_sound is playing on, or None
_intro_last_el = -1.0  # choreographed intro: how far the light hits have been fired
_intro_hit_n = 0
_prev_hw_buttons = {}
_held_channel = None  # Channel a physically-held button's sustained tone is playing on, or None
_held_color = None    # which color is currently held/sustaining, or None


def _aux_play(path, fallback_sound, loop=False, then=()):
    """Plays on the aux USB card; returns a pygame Channel only when it had
    to fall back to the main mixer (else None)."""
    if sfx_engine.play_replacing(path, loop=loop, then=then):
        return None
    ch = play_processed_sound(fallback_sound, volume=_volume(), loops=-1 if loop else 0)
    if then and not loop:
        # 2026-12-12: the USB card is offline, so the chained sounds (the wrong-answer buzzer after
        # the correct tone) play on the main speakers once the first one ends.
        import threading
        from audio.audio_engine import load_sound
        delay = 0.0
        try:
            delay = fallback_sound.get_length()
        except Exception:
            pass
        for path in then:
            def _go(p=path):
                try:
                    play_processed_sound(load_sound(p), volume=_volume())
                except Exception as e:
                    print(f"[SIMON] Chained sound failed: {e}")
            threading.Timer(delay, _go).start()
    return ch


def _volume():
    """Simon's beeps: full in a Tipsy Simon round (the music is ducked under them, 2026-12-12)."""
    return config.SIMON_ROUND_SOUND_VOLUME if state.simon_source == "round" else config.SIMON_SOUND_VOLUME


_grid_cache = {"mtime": None, "data": {}}
_downbeat_at = None  # wall time the pending first note should land on, or None


def _song_grid():
    """(bpm, first_beat_s, downbeat_idx) for the running song from the
    medley beat analysis, or None if it isn't analysed / the grid is
    unsure. Beat i lands at first_beat_s + i*60/bpm; beats with i % 4 ==
    downbeat_idx are the "one" of a bar."""
    try:
        path = config.resource_path(config.MEDLEY_ANALYSIS_FILE)
        m = os.path.getmtime(path)
        if m != _grid_cache["mtime"]:
            with open(path, "r", encoding="utf-8") as f:
                _grid_cache["data"] = json.load(f)
            _grid_cache["mtime"] = m
        a = _grid_cache["data"].get(os.path.basename(state.now_playing_path or ""))
        if not a or a.get("grid_conf", 0) < config.MEDLEY_MIN_GRID_CONF or not state.now_playing_started_at:
            return None
        name = os.path.basename(state.now_playing_path)
        db = config.SIMON_DOWNBEAT_OVERRIDES.get(name, a["downbeat"])
        return float(a["bpm"]), float(a["beat_phase"]), int(db) % 4
    except Exception:
        return None


def _next_downbeat(now):
    """Wall-clock time of the next bar "one" at least ~50ms away, or None."""
    g = _song_grid()
    if g is None:
        return None
    bpm, first, db = g
    period = 60.0 / bpm
    bar = period * 4
    origin = state.now_playing_started_at + first + db * period + config.SIMON_BEAT_OFFSET_SECONDS
    k = math.ceil((now + 0.05 - origin) / bar)
    return origin + k * bar


def _beat_step():
    """(on_seconds, gap_seconds) for one playback step, locked to the running
    song's tempo (state.dj_tempo_period = seconds per beat): one step = one
    beat, doubled/halved into a playable 0.45-0.9s range for very fast/slow
    songs. Only the tempo is known -- there's no beat-phase clock -- so steps
    run at the song's rate, not aligned to its downbeats. Falls back to the
    fixed config timing if the tempo is missing/silly."""
    g = _song_grid()
    try:
        p = 60.0 / g[0] if g else float(state.dj_tempo_period)
    except (TypeError, ValueError, ZeroDivisionError):
        p = 0.0
    if not (0.05 < p < 5.0):
        return config.SIMON_FLASH_ON_SECONDS, config.SIMON_FLASH_GAP_SECONDS
    while p < 0.45:
        p *= 2.0
    while p > 0.9:
        p /= 2.0
    return p * 0.62, p * 0.38


def _pad_color(pad):
    return config.SIMON_HW_COLOR_ORDER[pad]


def _start_held_sound(color, sound):
    """Starts (or restarts) a physically-held button's sustained tone/LED
    -- loops the sample indefinitely (audio/audio_engine.py::
    play_processed_sound's loops=-1) so a hold longer than the sample's
    natural length just keeps sounding, as one continuous tone, same as
    the real 1978 device. release() below cuts both the instant that
    physical button comes back up -- see poll_hardware()."""
    global _held_channel, _held_color, _held_on_aux
    _stop_held_sound()
    _held_channel = _aux_play(_PAD_WAVS[simon_sounds.index(sound)], sound, loop=True)
    _held_on_aux = _held_channel is None
    _held_color = color
    simon_hardware.set_led(color, True)


def _stop_held_sound():
    """Immediately cuts whatever's currently sustaining (if anything) --
    called on release, and defensively on every game-start/game-end
    transition so a held sound can never survive past the hold that
    started it."""
    global _held_channel, _held_color, _held_on_aux
    if _held_channel is not None:
        _held_channel.stop()
    if _held_on_aux:
        sfx_engine.stop_current()
        _held_on_aux = False
    if _held_color is not None:
        simon_hardware.set_led(_held_color, False)
    _held_channel = None
    _held_color = None


def _duck_music():
    """Deliberately a no-op: the music keeps playing through a Simon game
    (operator request 2026-10-15). Simon's sounds go to the aux USB card."""


def _restore_music():
    """No-op counterpart of _duck_music() -- nothing was ducked."""


_word_pool = None


def _maybe_pad_word(pad, now, seconds=None):
    """Deep rounds: sometimes tag this lit pad with a small word/symbol that
    graphics/matrix_canvas.py::_render_simon flashes inside the square."""
    global _word_pool
    if state.simon_round <= config.SIMON_WORD_AFTER_ROUND or random.random() >= config.SIMON_WORD_CHANCE:
        return
    if _word_pool is None:
        from graphics.text_render import text_width
        _word_pool = [w for w in config.SIMON_WORD_ADJECTIVES if text_width(w) <= config.SIMON_WORD_MAX_WIDTH_PX]
    state.simon_word = random.choice(_word_pool)
    state.simon_word_pad = pad
    state.simon_word_until = now + (seconds or _beat_step()[0])


def _schedule_first_step(now):
    """Starts a playback's first note on the next bar "one" of the running
    song (update()'s playback branch fires it); if the song has no usable
    beat grid, starts immediately as before."""
    global _downbeat_at
    t = _next_downbeat(now)
    if t is None:
        _downbeat_at = None
        _start_playback_step(now)
    else:
        _downbeat_at = t
        state.simon_active_pad = None
        print(f"[SIMON] First note on the downbeat in {t - now:.2f}s")


def _start_playback_step(now, ideal=None):
    """`ideal` = the exact grid time this step belongs to (so frame-rate
    jitter doesn't accumulate into drift off the beat)."""
    idx = state.simon_playback_index
    pad = state.simon_sequence[idx]
    _maybe_pad_word(pad, now)
    state.simon_active_pad = pad
    state.simon_active_pad_until = (ideal if ideal is not None else now) + _beat_step()[0]
    _aux_play(_PAD_WAVS[pad], simon_sounds[pad])
    simon_hardware.pulse_led(_pad_color(pad), duration=_beat_step()[0])


def _start_intro_step(now):
    """One step of the intro's continuous green-red-yellow-blue rotation
    (state.simon_playback_index free-runs 0-3-0-3... here, not tied to any
    real sequence yet) -- drives the physical LED the same way
    _start_playback_step() does; the matrix panel accent and marquee panel
    color follow state.simon_active_pad automatically via their own
    renderers."""
    pad = state.simon_playback_index % _PADS
    state.simon_active_pad = pad
    state.simon_active_pad_until = now + config.SIMON_FLASH_ON_SECONDS
    simon_hardware.pulse_led(_pad_color(pad), duration=config.SIMON_FLASH_ON_SECONDS)


def _begin_game(now):
    """Shared "start round 1" setup for both entry paths -- called directly
    by enter_simon() (joystick, no intro) and by _update_intro() once the
    hardware intro finishes."""
    state.simon_sequence = [random.randrange(_PADS)]
    state.simon_round = 1
    state.simon_phase = "playback"
    state.simon_playback_index = 0
    state.simon_playback_step_started_at = now
    state.simon_input_index = 0
    state.simon_active_pad = None
    state.simon_active_pad_held = False
    _stop_held_sound()
    _schedule_first_step(now)


def enter_simon():
    """Combo entry hook (inputs/gamepad.py): config.SIMON_ENTRY_BUTTONS
    held simultaneously while in DJ_MODE. No intro -- starts playback
    immediately, same as before this module grew a hardware entry path."""
    global _last_update_at, _downbeat_at
    now = time.time()
    _downbeat_at = None
    state.mode = state.MODE_SIMON
    state.simon_source = "joystick"
    _last_update_at = None
    _duck_music()
    _begin_game(now)
    print("GAME MODE TRANSITION: Simon initialized via secret combo")


def enter_simon_hardware():
    """Physical-button entry hook (poll_hardware() below, any of the 4
    arcade buttons): arms the "It's Simon!" intro -- top-strip banner/white
    marquee chase plus a continuous green-red-yellow-blue rotation across
    panels 3-6 (marquee color, matrix accent, and the physical LEDs
    together) while audio/gameMusic/simon.wav plays -- then falls into
    _begin_game() the instant that finishes (see _update_intro())."""
    global _last_update_at, _intro_channel, _intro_on_aux, _downbeat_at, _intro_last_el, _intro_hit_n
    now = time.time()
    _intro_last_el = -1.0
    _intro_hit_n = 0
    _downbeat_at = None
    state.mode = state.MODE_SIMON
    state.simon_source = "hardware"
    state.simon_phase = "intro"
    state.simon_intro_started_at = now
    state.simon_playback_index = 0
    state.simon_playback_step_started_at = now
    state.simon_active_pad = None
    state.simon_active_pad_held = False
    _stop_held_sound()
    _last_update_at = None
    _duck_music()
    _intro_channel = _aux_play(_INTRO_WAV, simon_intro_sound)
    _intro_on_aux = _intro_channel is None
    _start_intro_step(now)
    print("GAME MODE TRANSITION: Simon initialized via hardware button press")


def enter_simon_round():
    """Tipsy Simon ROUND (2026-12-12, drivers/simon_round.py): the "It's Simon!" jingle and rotation
    (same as the hardware entry), but then the "1 UP / GO!" screen waits for the green button
    instead of the short GET READY pause, there is no round cap, and the game ends on the "final"
    score screen (simon_round.py scores it and hands over to the intermission)."""
    enter_simon_hardware()
    state.simon_source = "round"


def round_points(rounds_cleared):
    """2026-12-13 (operator): 100 x the rounds cleared, flat (the double-past-10 bonus is gone)."""
    return config.SIMON_ROUND_POINTS * max(0, int(rounds_cleared))


def round_new_player(now):
    """Tipsy Simon round, NEW PLAYER? -> YES (drivers/simon_round.py): back to the GO! screen for the
    next player -- no jingle; green starts their game."""
    global _downbeat_at
    _downbeat_at = None
    state.simon_sequence = []
    state.simon_round = 1
    state.simon_active_pad = None
    state.simon_active_pad_held = False
    _stop_held_sound()
    state.simon_phase = "go"
    state.simon_go_started_at = now


def _round_game_over(now, why):
    """A Tipsy Simon round's game is over (miss / timeout): the final score screen."""
    rounds_cleared = max(0, state.simon_round - 1)
    state.simon_sequence = state.simon_sequence or [0]
    state.simon_active_pad = None
    state.simon_active_pad_held = False
    _stop_held_sound()
    state.simon_phase = "final"
    state.simon_final_started_at = now
    state.simon_final_rounds = rounds_cleared
    state.simon_final_points = round_points(rounds_cleared)
    print(f"[SIMON] Round game over ({why}): {rounds_cleared} round(s) = {state.simon_final_points} points.")
    from drivers import simon_round
    simon_round.on_game_over(rounds_cleared, state.simon_final_points)


def exit_simon():
    """Exit hook (inputs/gamepad.py, simon_exit_1/simon_exit_2): immediately
    halts the game loop and returns to DJ_MODE -- normal DJ visuals/
    lighting resume on the very next frame, same as Space Invaders exit."""
    global _downbeat_at
    _downbeat_at = None
    state.simon_sequence = []
    state.simon_active_pad = None
    state.simon_active_pad_held = False
    _stop_held_sound()
    state.mode = state.MODE_DJ
    _restore_music()
    print("SIMON EXIT: Returned to DJ Mode")


def press(pad, hold=False):
    """Registers a player guess for pad 0-3 -- fed from either the
    joystick's simon_select_1..4 bindings (inputs/gamepad.py, hold=False,
    unchanged fixed-duration flash-and-play since a joystick release isn't
    tracked anywhere in this codebase) or the physical arcade buttons
    (poll_hardware() below, hold=True: the pad's LED/tone sustain for as
    long as the button stays down -- release() cuts them the instant it
    comes back up, closer to the real 1978 device than a fixed flash).
    Both are live whenever state.mode == MODE_SIMON, regardless of which
    one started the game. No-op outside the "input" phase (playback still
    running, or a miss is being displayed)."""
    if state.simon_phase == "go":
        # Tipsy Simon round: "1 UP / GO!" -- green starts the game.
        if pad == 0:
            # 2026-12-13 (operator): no green tone on GO -- it sounded like the first note of round 1's pattern
            simon_hardware.pulse_led("green", duration=config.SIMON_FLASH_ON_SECONDS)
            print("[SIMON] GO! pressed -- round 1.")
            _begin_game(time.time())
        return
    if state.simon_phase != "input":
        return
    now = time.time()
    state.simon_last_input_at = now
    state.simon_active_pad = pad
    state.simon_active_pad_held = hold
    color = _pad_color(pad)
    _maybe_pad_word(pad, now, 0.6)
    if not hold:
        state.simon_active_pad_until = now + config.SIMON_FLASH_ON_SECONDS
        simon_hardware.pulse_led(color, duration=config.SIMON_FLASH_ON_SECONDS)

    expected = state.simon_sequence[state.simon_input_index]
    if pad != expected:
        state.simon_phase = "fail"
        state.simon_fail_started_at = now
        state.simon_active_pad_held = False  # _update_fail owns simon_active_pad exclusively from here
        # Plays the CORRECT pad's sound (not the pressed one) -- the
        # repeating flash in _update_fail is visual-only after this.
        if state.simon_source in ("hardware", "round"):
            # Correct tone once, then straight into the wrong-answer buzzer
            # (one aux-card sequence -- no held loop to be cut by release()).
            _aux_play(_PAD_WAVS[expected], simon_sounds[expected], then=(_BUZZER_WAV,))
        elif hold:
            _start_held_sound(color, simon_sounds[expected])
        else:
            _aux_play(_PAD_WAVS[expected], simon_sounds[expected])
        print(f"[SIMON] Miss on step {state.simon_input_index} -- round {state.simon_round} over")
        if state.simon_source in ("hardware", "round"):
            # The hardware path is the one that actually ENDS the game
            # (joystick misses just auto-restart into a fresh round 1) --
            # 2026-09-17 operator feedback: it felt "lonely" sitting through
            # the fail-flash + score-review hold in near silence before
            # _update_score_review() finally un-ducked the music at the
            # very end. Chains the same wrong-answer buzzer the trivia
            # rounds use straight into a round of applause, and brings the
            # DJ deck back up right now instead of waiting.
            play_processed_sound(pick_random_applause(), volume=_volume())
            _restore_music()
            honk_engine.simon_lost()   # duck-call SUPER BLAST
            strobe_engine.flash(config.STROBE_SIMON_LOST_SECONDS, "(lost Simon)")
        return

    if hold:
        _start_held_sound(color, simon_sounds[pad])
    else:
        _aux_play(_PAD_WAVS[pad], simon_sounds[pad])
    state.simon_input_index += 1
    if state.simon_input_index >= len(state.simon_sequence):
        state.simon_round += 1
        state.simon_sequence.append(random.randrange(_PADS))
        state.simon_phase = "playback"
        relay_engine.pulse_point_relay()
        state.simon_playback_index = -1  # sentinel: round-break pending, see update()'s "playback" branch
        # Deliberately NOT clearing state.simon_active_pad here -- it's
        # still lit/sounding from this exact press, and clearing it now
        # would stomp that out before a single frame ever rendered it.
        # update()'s "playback" branch lets it finish naturally (a fixed
        # flash for hold=False, or the player's own release for hold=True
        # -- see release() below) THEN starts the break.
        state.simon_playback_step_started_at = now
        print(f"[SIMON] Round cleared -- {config.SIMON_ROUND_BREAK_SECONDS}s break, then round {state.simon_round}")
        if state.simon_source == "round":
            from drivers import simon_round
            simon_round.on_round_cleared(state.simon_round - 1)
            return      # a Tipsy Simon round has no cap: play on
        from drivers import solo_challenge
        if solo_challenge.simon_round_cleared(state.simon_round - 1):
            return      # a solo challenge was just won: Simon is closed


def release(color):
    """Physical-button release hook (poll_hardware() below): if `color` is
    the button currently sustaining a held tone/LED (_start_held_sound()),
    cuts both immediately -- the "stop the instant you let go" half of the
    1978-device emulation. Only clears state.simon_active_pad/advances the
    round-break timer if state.simon_active_pad_held is still True, i.e.
    this hold hasn't already been superseded by the fail flash (a miss
    flips simon_active_pad_held False right away in press(), since
    _update_fail owns simon_active_pad exclusively from that point --
    release() here should still cut the held MISS sound/LED, just not
    touch simon_active_pad anymore)."""
    if color != _held_color:
        return
    _stop_held_sound()
    if state.simon_active_pad_held:
        state.simon_active_pad = None
        state.simon_active_pad_held = False
        if state.simon_phase == "playback" and state.simon_playback_index < 0:
            # This was the round's clearing press -- the break timer starts
            # now that the button has actually come back up, not whenever
            # the press itself happened.
            state.simon_playback_step_started_at = time.time()


def _update_intro(now):
    """Advances the hardware intro's continuous pad rotation (reuses the
    same on/gap timing as a real playback step) and, once audio/gameMusic/
    simon.wav finishes playing (or, failing that, a fallback/hard-cap timer
    so a missing/stuck audio asset can never hang the intro forever), hands
    off to the "get_ready" pause rather than starting the game directly.

    2026-12-14: with the new simon.wav's choreography (drivers/simon_intro_show.py) the pads, marquee
    colour and physical button LEDs follow the song's light hits instead of the free-running rotation."""
    global _intro_last_el, _intro_hit_n
    if simon_intro_show.available():
        el = now - state.simon_intro_started_at
        for h in simon_intro_show.hits_between(_intro_last_el, el):
            pads = h["pads"]
            state.simon_active_pad = pads[_intro_hit_n % len(pads)]
            state.simon_active_pad_until = now + h["d"]
            _intro_hit_n += 1
            for p in pads:
                simon_hardware.pulse_led(_pad_color(p), duration=h["d"])
        _intro_last_el = el
        if state.simon_active_pad is not None and now >= state.simon_active_pad_until:
            state.simon_active_pad = None
    elif state.simon_active_pad is not None:
        if now >= state.simon_active_pad_until:
            state.simon_active_pad = None
            state.simon_playback_step_started_at = now
    else:
        if now - state.simon_playback_step_started_at >= _beat_step()[1]:
            state.simon_playback_index += 1
            _start_intro_step(now)

    elapsed = now - state.simon_intro_started_at
    if _intro_on_aux:
        intro_done = not sfx_engine.is_busy()
    elif _intro_channel is not None:
        intro_done = not _intro_channel.get_busy()
    else:
        intro_done = elapsed >= config.SIMON_INTRO_FALLBACK_SECONDS
    intro_done = intro_done or elapsed >= config.SIMON_INTRO_MAX_SECONDS

    if intro_done:
        state.simon_active_pad = None
        if state.simon_source == "round":
            state.simon_phase = "go"
            state.simon_go_started_at = now
            from drivers import simon_round
            simon_round.on_jingle_done(now)
            return
        state.simon_phase = "get_ready"
        state.simon_get_ready_started_at = now


def _update_get_ready(now):
    """Pause after the intro jingle ends and before round 1's first tone
    plays (config.SIMON_GET_READY_SECONDS) -- "GET READY" banner (graphics/
    matrix_canvas.py::_render_simon) and the marquee's theater chase
    (drivers/wled_engine.py::_apply_simon) keep running, no pad lit, until
    this elapses, then falls into _begin_game() same as the old direct
    intro->game transition did."""
    if now - state.simon_get_ready_started_at >= config.SIMON_GET_READY_SECONDS:
        _begin_game(now)


def _update_fail(now):
    """Loss sequence: the correct answer's LED (physical + matrix accent +
    marquee panel, all keyed off state.simon_active_pad/simon_hardware.
    set_led()) flashes at config.SIMON_LOSS_FLASH_PERIOD_SECONDS/_DUTY for
    SIMON_FAIL_HOLD_SECONDS, then either hands off to "score_review"
    (hardware entry -- see _update_score_review()) or starts a fresh round
    immediately (joystick combo, unchanged Easter-egg behavior)."""
    correct_pad = state.simon_sequence[state.simon_input_index]
    color = _pad_color(correct_pad)
    on_seconds = config.SIMON_LOSS_FLASH_PERIOD_SECONDS * config.SIMON_LOSS_FLASH_DUTY
    cycle = (now - state.simon_fail_started_at) % config.SIMON_LOSS_FLASH_PERIOD_SECONDS
    lit = cycle < on_seconds
    state.simon_active_pad = correct_pad if lit else None
    simon_hardware.set_led(color, lit)

    if now - state.simon_fail_started_at < config.SIMON_FAIL_HOLD_SECONDS:
        return

    simon_hardware.set_led(color, False)
    if state.simon_source == "round":
        _round_game_over(now, "miss")
        return
    if state.simon_source == "hardware":
        state.simon_active_pad = None
        state.simon_phase = "score_review"
        state.simon_score_review_started_at = now
    else:
        state.simon_sequence = [random.randrange(_PADS)]
        state.simon_round = 1
        state.simon_phase = "playback"
        state.simon_playback_index = 0
        state.simon_playback_step_started_at = now
        _schedule_first_step(now)


def _update_score_review(now):
    """Extended hold on the final score display after a hardware loss
    (config.SIMON_SCORE_REVIEW_SECONDS) -- the round count stays on screen
    (graphics/matrix_canvas.py::_render_simon) and the marquee's theater
    chase resumes around it (drivers/wled_engine.py::_apply_simon, which
    was off for the whole "playback"/"input"/"fail" span) before the game
    actually ends and returns to DJ mode."""
    if now - state.simon_score_review_started_at < config.SIMON_SCORE_REVIEW_SECONDS:
        return
    rounds_cleared = state.simon_round - 1
    state.simon_sequence = []
    state.mode = state.MODE_DJ
    _restore_music()
    print(f"[SIMON] Hardware game over -- {rounds_cleared} round(s) cleared. Returning to DJ mode.")


def _handle_input_timeout(now):
    """No button pressed for config.SIMON_INPUT_TIMEOUT_SECONDS while
    waiting on the player -- an immediate, unceremonious return to DJ mode
    (no flash/announcement, unlike a miss) regardless of which entry path
    started the game (still experimental/tunable per operator feedback,
    2026-09-13)."""
    rounds_cleared = state.simon_round - 1
    if state.simon_source == "round":
        print(f"[SIMON] No input for {config.SIMON_INPUT_TIMEOUT_SECONDS}s -- the round's game is over.")
        _round_game_over(now, "timeout")
        return
    state.simon_sequence = []
    state.simon_active_pad = None
    state.mode = state.MODE_DJ
    _restore_music()
    print(f"[SIMON] No input for {config.SIMON_INPUT_TIMEOUT_SECONDS}s -- "
          f"timing out ({rounds_cleared} round(s) cleared). Returning to DJ mode.")


def update(now):
    """Per-frame poll, called from inputs/gamepad.py::process_events() only
    while state.mode == MODE_SIMON."""
    global _last_update_at, _downbeat_at
    if _last_update_at is None:
        _last_update_at = now
    _last_update_at = now

    if state.simon_phase == "intro":
        _update_intro(now)

    elif state.simon_phase == "get_ready":
        _update_get_ready(now)

    elif state.simon_phase == "playback":
        if _downbeat_at is not None:
            # Waiting for the bar "one" (see _schedule_first_step()).
            if now >= _downbeat_at:
                t = _downbeat_at
                _downbeat_at = None
                _start_playback_step(now, ideal=t)
        elif state.simon_playback_index < 0:
            # Round-break pending (see press()'s round-clear block): first
            # let the player's own final press finish -- a fixed on-screen
            # flash for a joystick press, or the player's own release for a
            # held hardware press (release() advances things from there,
            # this branch just waits) -- THEN count the
            # SIMON_ROUND_BREAK_SECONDS pause before replaying the sequence
            # from its very first note.
            if state.simon_active_pad_held:
                pass  # still physically held -- release() starts the break timer
            elif state.simon_active_pad is not None:
                if now >= state.simon_active_pad_until:
                    state.simon_active_pad = None
                    state.simon_playback_step_started_at = now  # break timer starts now
            elif now - state.simon_playback_step_started_at >= config.SIMON_ROUND_BREAK_SECONDS:
                state.simon_playback_index = 0
                _schedule_first_step(now)
        elif state.simon_active_pad is not None:
            if now >= state.simon_active_pad_until:
                state.simon_active_pad = None
                # Gap measured from the IDEAL end of the pad, not from this
                # frame, so steps stay on the beat grid.
                state.simon_playback_step_started_at = state.simon_active_pad_until
        else:
            if now - state.simon_playback_step_started_at >= _beat_step()[1]:
                state.simon_playback_index += 1
                if state.simon_playback_index >= len(state.simon_sequence):
                    state.simon_phase = "input"
                    state.simon_input_index = 0
                    state.simon_last_input_at = now
                else:
                    _start_playback_step(now, ideal=state.simon_playback_step_started_at + _beat_step()[1])

    elif state.simon_phase == "input":
        # A held hardware press ignores simon_active_pad_until entirely --
        # it's cleared by release() instead, whenever the button actually
        # comes back up.
        if (state.simon_active_pad is not None and not state.simon_active_pad_held
                and now >= state.simon_active_pad_until):
            state.simon_active_pad = None
        if now - state.simon_last_input_at >= config.SIMON_INPUT_TIMEOUT_SECONDS:
            _handle_input_timeout(now)

    elif state.simon_phase == "fail":
        _update_fail(now)

    elif state.simon_phase == "score_review":
        _update_score_review(now)

    elif state.simon_phase == "go":
        pass        # waiting for the green button (press())

    elif state.simon_phase == "final":
        from drivers import simon_round
        simon_round.update_final(now)


def _close_trivia_confirm():
    # LEDs follow state.trivia_confirm_active via inputs/gamepad.py::_sync_panel_leds()
    state.trivia_confirm_active = False


def _poll_trivia_confirm(pressed_colors):
    """"TRIVIA QUESTION?" confirm (auto-start jukebox mode, opened by the red
    button -- see poll_hardware()): green = YES, turns trivia on for the rest
    of this autoplay session; red or anything else = NO."""
    _close_trivia_confirm()
    if "green" in pressed_colors:
        state.questions_suppressed = False
        print("[JUKEBOX] Trivia enabled by operator -- questions resume.")
    else:
        print("[JUKEBOX] Trivia confirm declined -- staying jukebox.")


_yellow_down_at = 0.0
_yellow_long_fired = False
_yellow_was_down = False


def _dj_idle_live():
    return (state.mode == state.MODE_DJ and state.show_phase == "live"
            and not state.intermission_active and not state.price_game_active
            and not state.westminster_active and not state.win_sequence_active)


def _poll_yellow_hold(buttons, now):
    """Yellow (DJ mode, live, idle only): a SHORT press auditions the ending,
    a LONG press (config.MEDLEY_LONG_PRESS_SECONDS) starts -- or, while one is
    running, stops -- Dance Medley mode. Short-press action fires on release
    so it can be told apart from a hold."""
    global _yellow_down_at, _yellow_long_fired, _yellow_was_down
    down = bool(buttons.get("yellow"))
    if down and not _yellow_was_down:
        _yellow_down_at = now if (_dj_idle_live() and not state.trivia_confirm_active) else 0.0
        _yellow_long_fired = False
    elif down and _yellow_down_at and not _yellow_long_fired:
        if now - _yellow_down_at >= config.MEDLEY_LONG_PRESS_SECONDS:
            _yellow_long_fired = True
            from drivers import medley_engine
            if medley_engine.is_active():
                medley_engine.stop("yellow long-press")
            else:
                res = medley_engine.start()
                if not res.get("ok"):
                    print(f"[MEDLEY] Not started: {res.get('error')}")
                    state.set_message("NO MEDLEY", 1.5)
    elif not down and _yellow_was_down:
        if _yellow_down_at and not _yellow_long_fired and _dj_idle_live():
            from drivers import medley_engine
            if not medley_engine.is_active():
                from drivers import auto_dj_engine
                auto_dj_engine.audition_ending()
        _yellow_down_at = 0.0
    _yellow_was_down = down


_shutdown_combo_since = 0.0


def _poll_shutdown_combo(buttons):
    """Global (every mode and phase): green + blue held together for
    SHUTDOWN_PANEL_COMBO_HOLD_SECONDS -> blackout + Pi poweroff. Monotonic
    clock, same as the GPIO26 kill switch it backs up."""
    global _shutdown_combo_since
    if not all(buttons.get(c) for c in config.SHUTDOWN_PANEL_COMBO_COLORS):
        _shutdown_combo_since = 0.0
        return
    mono = time.monotonic()
    if not _shutdown_combo_since:
        _shutdown_combo_since = mono
    elif mono - _shutdown_combo_since >= config.SHUTDOWN_PANEL_COMBO_HOLD_SECONDS:
        _shutdown_combo_since = mono + 3600  # latch; cleared on release
        from drivers import shutdown_button
        shutdown_button.request("PANEL BUTTONS (GREEN+BLUE HOLD)")


def poll_hardware(now):
    """Per-frame poll, called unconditionally from inputs/gamepad.py::
    process_events() regardless of mode -- the physical arcade buttons work
    as: live player input once any Simon game is in its "input" phase; the
    boot panel menu (drivers/panel_menu.py, 2026-10-17); a general answer-select-and-score input
    for ANY live trivia round (2026-09-16, drivers/live_round_engine.py::
    is_round_active()) -- checked ahead of Simon-entry specifically so a
    button press can never accidentally launch Simon instead of scoring,
    for as long as a round (mystery band included) is live and ungraded;
    and finally, from DJ mode with nothing else active, green enters Simon
    and red is a manual "next song" (2026-09-17: green is now the single,
    unambiguous entry point -- it used to be any of the 4). Edge-triggered off
    simon_hardware.read_buttons()'s level snapshot (a color must go
    False->True for a press, True->False for a release, between polls) so
    holding a button down can't fire a repeated press or a double entry."""
    global _prev_hw_buttons, _yellow_down_at
    if state.trivia_confirm_active and now >= state.trivia_confirm_until:
        _close_trivia_confirm()  # confirm timed out untouched
    buttons = simon_hardware.read_buttons()
    if not buttons:
        return
    _poll_shutdown_combo(buttons)
    _poll_yellow_hold(buttons, now)
    pressed_colors = [c for c, is_down in buttons.items() if is_down and not _prev_hw_buttons.get(c)]
    released_colors = [c for c, is_down in buttons.items() if not is_down and _prev_hw_buttons.get(c)]
    _prev_hw_buttons = buttons

    from drivers import panel_led_engine  # press feedback LEDs (gamepad._sync_panel_leds draws them)
    for color in pressed_colors:
        panel_led_engine.note_press(color)
    for color in released_colors:
        panel_led_engine.note_release(color, now)

    from drivers import pitch_demo
    if pitch_demo.active():
        # Pitch Demo (drivers/pitch_demo.py): only its armed button does anything
        for color in pressed_colors:
            pitch_demo.on_press(color, now)
        return

    if state.show_phase == "setup":
        # Boot menu (drivers/panel_menu.py) owns the buttons: presses and
        # releases both matter there (long presses act on release).
        from drivers import panel_menu
        for color in pressed_colors:
            panel_menu.on_press(color, now)
        for color in released_colors:
            panel_menu.on_release(color, now)
        return

    for color in released_colors:
        release(color)

    if not pressed_colors:
        return

    from drivers import round_engine
    if round_engine.ff_intro_active():
        # Fastest Finger intro screen: red starts the medley; nothing else does anything.
        if "red" in pressed_colors:
            round_engine.ff_intro_skip("red panel button")
        return

    if state.trivia_confirm_active:
        _poll_trivia_confirm(pressed_colors)
        return

    if state.medley_active:
        from drivers import medley_engine, medley_game
        if medley_engine.in_bed_hold():
            # vocal-drop bed (winner screen up): ANY button ends it and goes
            # back to normal play; a yellow press must not also audition
            _yellow_down_at = 0.0
            medley_engine.end_bed(f"{pressed_colors[0]} button")
            return
        if medley_game.enabled() and ("green" in pressed_colors or "red" in pressed_colors):
            # Dance Medley game: green = TRUE, red = FALSE (one tap, first tap
            # counts). Red no longer leaves the medley while the game is on --
            # use the remote's EXIT MEDLEY MODE or a yellow long-press.
            medley_game.answer_panel("green" in pressed_colors)
            return

    if state.mode == state.MODE_SIMON:
        if state.simon_phase == "input":
            press(config.SIMON_HW_COLOR_ORDER.index(pressed_colors[0]), hold=True)
        elif state.simon_phase == "go" and "green" in pressed_colors:
            press(0)
        elif state.simon_phase == "final" and state.simon_source == "round":
            from drivers import simon_round       # NEW PLAYER? yellow = NO, blue = YES (2026-12-13)
            simon_round.on_button(pressed_colors[0])
        return

    if state.show_phase == "dark":
        # BLACK, a saved show loaded: ANY button starts it (same call as the
        # app's BEGIN button / joystick X-).
        from drivers import show_engine
        show_engine.begin_intro()
        return

    if state.show_phase == "intro":
        from drivers import live_round_engine, show_engine
        if state.show_practice_started_at:
            # Practice question (2026-12-03): the panel buttons answer / skip the answer hold as usual.
            if live_round_engine.is_round_active():
                from inputs import gamepad
                gamepad.select_and_grade_quiz_answer(config.SIMON_HW_COLOR_ORDER.index(pressed_colors[0]))
            elif state.mode == state.MODE_GAME and state.quiz_locked:
                state.quiz_skip_wait_requested = True
            return
        # Intro theme looping under the host: ANY button moves the show on
        # (wheel / stab / first song). Ignored once it is already moving.
        show_engine.skip_intro()
        return

    if state.show_phase in ("countdown", "outro") or state.show_spin_active:
        return

    if state.show_background:
        # After the show: lights are out and the mellow music plays; any
        # Simon button wakes the panel setup page to pick the next show.
        from drivers import show_engine
        show_engine.back_to_menu()
        return

    # Lazy import: importing drivers at this module's top level risks the
    # same import-order cycle drivers/mystery_band_engine.py works around.
    from drivers import live_round_engine
    if live_round_engine.is_round_active():
        from inputs import gamepad
        gamepad.select_and_grade_quiz_answer(config.SIMON_HW_COLOR_ORDER.index(pressed_colors[0]))
        return

    # Backup skip (2026-09-18): a graded round just sitting in its
    # post-grade wait (celebration hold, correction-text hold, or the
    # stats page -- is_round_active() above is already False by now, so
    # this can't collide with scoring a live answer) can occasionally run
    # far longer than expected, e.g. a True/False question whose correct
    # answer is False but never got a correction string back from the AI
    # holds on a bare "FALSE" for the full celebration_hold duration with
    # nothing explaining why, and no way to move on short of waiting it
    # out. ANY panel button here flags graphics/matrix_canvas.py::
    # _render_quiz_mode() to jump straight past whatever's left of the
    # wait on the very next frame, same as if the hold had simply elapsed.
    if state.mode == state.MODE_GAME and state.quiz_locked:
        state.quiz_skip_wait_requested = True
        return

    # Intermission (post-win, between games): RED stays live as the MC's
    # "next song" button (2026-10-15); green (Simon) / blue (trivia confirm)
    # stay disabled, same as before.
    if (state.intermission_active and "red" in pressed_colors and state.mode == state.MODE_DJ
            and state.show_phase == "live" and not state.price_game_active
            and not state.westminster_active and not state.win_sequence_active):
        from drivers import deck_orchestrator
        deck_orchestrator.trigger_track_move("next")
        return

    # PHYSICAL ARCADE-BUTTON MAP -- one place to spot conflicts when panel
    # button features are added/removed (operator is actively changing them):
    #   setup phase : the panel menu (drivers/panel_menu.py) -- green/red
    #                 = PREV/MORE, YES/NO, OLDER/NEWER (dark when nothing to
    #                 do), yellow/blue = back/next, long presses:
    #                 yellow = page 1, blue = GO NOW, green = diagnostics
    #   dark (BLACK): ANY button = start the loaded show
    #   intro phase : ANY button = move on (wheel / stab / first song)
    #   wheel spin  : ignored
    #   background music after the show: ANY button = encore
    #   trivia confirm (jukebox): green = YES, red/other = NO
    #   live round / Simon input : all four = answer / pad presses
    #   graded round waiting     : any = skip the wait
    #   DJ mode, live, idle      : green = Simon, red = next song (reject),
    #                              blue = TRIVIA QUESTION? (jukebox mode only),
    #                              yellow SHORT = audition the ending,
    #                              yellow LONG (hold) = start/stop DANCE MEDLEY,
    #                              red during a medley = leave it (reject),
    #                              EXCEPT while the medley GAME is on (questions not
    #                              suppressed): green = TRUE, red = FALSE answers;
    #                              vocal-drop bed (winner screen held): ANY = end
    #                              the bed, back to normal play
    # The last group is the ONLY place blue/yellow/red act as features; the
    # branches above it return first, so none of them fire during gameplay.
    #
    # Entry (green only, 2026-09-17 -- a single, unambiguous point of
    # entry instead of any of the 4) / next-song (red), from DJ mode, only
    # during a live show and only when nothing else is already taking over
    # DJ-mode rendering/lighting (Price Game intro, Westminster, or the
    # post-win applause sequence can all be active while state.mode is
    # still MODE_DJ).
    if (state.mode == state.MODE_DJ and state.show_phase == "live"
            and not state.intermission_active and not state.price_game_active
            and not state.westminster_active and not state.win_sequence_active):
        if "green" in pressed_colors and state.medley_active:
            pass  # never start Simon over a running medley
        elif "green" in pressed_colors:
            enter_simon_hardware()
        elif "blue" in pressed_colors and state.questions_suppressed:
            # Jukebox mode (auto-start, or the Setup "suppress questions"
            # box): blue asks "TRIVIA QUESTION?" (green = yes, red = no --
            # see _poll_trivia_confirm). Blue does nothing when questions are
            # already on.
            state.trivia_confirm_active = True
            state.trivia_confirm_until = now + config.JUKEBOX_TRIVIA_CONFIRM_TIMEOUT_SECONDS
            # green/red light via inputs/gamepad.py::_sync_panel_leds()
        elif "yellow" in pressed_colors:
            pass  # handled by _poll_yellow_hold(): short = audition, long = medley
        elif "red" in pressed_colors:
            # Lazy import: same import-order-cycle reasoning as the other
            # lazy imports above.
            from drivers import deck_orchestrator, medley_engine
            if medley_engine.is_active():
                medley_engine.stop("red button")  # reject: leave the medley for normal play
            else:
                deck_orchestrator.trigger_track_move("next")
