"""drivers/accent_engine.py
Driver for the third ESP32 (stock WLED, 120-lamp "outlines" accent
strip), rebuilt 2026-09-15 against the replacement board -- see the
long comment above config.ACCENT_WLED_MAC for the full history of why
the original WeGoIOT board was abandoned.

This board enumerates on the exact same Silicon Labs CP2102 VID/PID
(and blank embedded serial number) as the matrix board (drivers/
led_bridge.py) and marquee board (drivers/wled_engine.py). Those two
tell each other apart via drivers/serial_ports.py's heartbeat
elimination, but that scheme only ever handled two indistinguishable
candidates -- with three, it briefly caused a real main-loop stall
(2026-09-14) bouncing between them. Instead of extending that
elimination scheme, this module positively identifies its own board:
it asks each unclaimed CP2102 candidate for its WLED info ({"v":true}
over serial) and checks the returned "mac" field against
config.ACCENT_WLED_MAC, burned into this specific chip at manufacture.
Any candidate that doesn't match is left untouched (closed again
immediately) for led_bridge.py/wled_engine.py to sort out as before.

The whole scan-probe-identify sequence runs on a background thread,
not the shared main loop -- probing means a blocking read waiting for
WLED's JSON reply, and doing that inline in main.py's frame loop would
be exactly the class of stall this design is meant to avoid.

No-op everywhere (with a one-line log at import) if pyserial isn't
available, so this stays safe to import from the Windows dev machine.
"""
import json
import queue
import threading
import time

import config
from drivers import color_utils, oz_story, serial_ports
from state import state

try:
    import serial
    import serial.tools.list_ports
    _AVAILABLE = True
except ImportError:
    serial = None
    _AVAILABLE = False

_link = None
_lock = threading.Lock()
_effect_index = 0
_scan_thread = None
_stop_scanning = threading.Event()

# Serial write hand-off to _sender_loop's dedicated thread (2026-09-18) --
# see that function's docstring for why _send() can't write inline on
# whatever thread calls it. A real FIFO queue, NOT a single overwritable
# slot (that was the original shape here, matching drivers/wled_engine.py's
# own _serial_lock/_serial_send_ready/_serial_pending) -- confirmed live
# 2026-09-25 that a single slot silently drops frames whenever two
# unrelated _send() calls land in the same tick before the sender thread
# wakes to drain the first one. sync_to_show_state() does exactly that on
# every look change: it sends the new "seg" payload, then immediately
# forces a brightness resend in the same call (see that function's
# docstring), and the second _send() was overwriting the first before it
# ever reached the wire -- the board kept the color/effect it already had
# and only ever picked up the brightness half, matching the "no control
# except brightness" symptom exactly. A queue.Queue preserves every
# distinct payload in order; the "stale frame superseded by a newer one"
# tolerance this module is built around only ever applied to the SAME
# kind of update (a look overtaken by a newer look), never to two
# different fields like this.
_send_queue = queue.Queue()

_PROBE_SETTLE_S = 0.3
_PROBE_REPLY_WAIT_S = 0.5
_PROBE_TOTAL_S = 4.0   # whole probe budget; see _open_and_probe()
_RESCAN_INTERVAL_S = 5.0

if not _AVAILABLE:
    print("[ACCENT] pyserial not available on this host -- outline-strip control will report unavailable.")


def available():
    return _link is not None


def init():
    """Starts the background identify/connect thread -- call once from
    main.py at startup. Safe to call on a host without pyserial, or if
    already running (no-ops). Keeps retrying on its own interval if the
    board isn't found yet or gets unplugged later.

    Re-enabled 2026-09-15 (second time) now that drivers/wled_engine.py
    also positively verifies its own board by MAC (config.MARQUEE_WLED_MAC)
    instead of blindly grabbing the first unclaimed candidate. That gap
    was what broke this the first time it was enabled today: with this
    module correctly claiming its board by MAC and led_bridge.py
    claiming its board by heartbeat, wled_engine.py's old blind guess
    had nowhere else to land except the real matrix board, and its
    since-disabled self-correction never caught the mistake -- see
    wled_engine.py's git history/comments for the full incident. All
    three modules now positively verify their own board by a different
    method each (heartbeat / MAC / MAC), so none of them should ever be
    able to squat on either of the others' ports again."""
    global _scan_thread
    if not _AVAILABLE or _scan_thread is not None:
        return
    _stop_scanning.clear()
    _scan_thread = threading.Thread(target=_scan_loop, daemon=True)
    _scan_thread.start()


def cleanup():
    """Called from main.py's shutdown teardown -- stops the scan thread
    and releases the port."""
    global _link, _scan_thread
    _stop_scanning.set()
    with _lock:
        if _link is not None:
            serial_ports.release(_link.port)
            _link.close()
            _link = None
    _scan_thread = None


def current_effect():
    return config.ACCENT_TEST_EFFECTS[_effect_index]


def next_effect():
    """Steps to the next effect in config.ACCENT_TEST_EFFECTS and sends
    it to the board. Returns the effect id sent, or None if the link
    isn't available."""
    global _effect_index
    if not available():
        return None
    _effect_index = (_effect_index + 1) % len(config.ACCENT_TEST_EFFECTS)
    fx = config.ACCENT_TEST_EFFECTS[_effect_index]
    _send({"seg": {"fx": fx}})
    return fx


_manual_override = None  # None (auto-sync) or "top"/"all" while a manual movie-chase test is forced
_story_bolts = 0  # lightning strikes already flashed for the story song (drivers/oz_story.py)
_blackout_sent = False  # admin blackout: board switched off (drivers/blackout_engine.py)
_last_sent_look = None  # (fx, r, g, b, sx) tuple last actually sent, so sync_to_show_state() only sends on real change
_pending_override = None  # (due_time, payload) preset color override waiting on its preset to load -- see _send_preset()
_preset_segments_active = False  # True once the board may be split into several segments -- see _with_segment_reset()
_last_sent_bri = None  # top-level brightness last actually sent -- tracked independently of _last_sent_look (see
# sync_to_show_state()) since brightness is a single global dial that applies uniformly whether the board is
# currently showing a raw effect or a preset, unlike fx/col/sx which differ per look.
_last_sent_preset_speed = None  # sx last applied to a preset's segments -- tracked separately since the
# ("preset", id, color_index) look tuple doesn't include speed (a raw look's sx lives in the tuple itself and so
# is already covered by the normal look-changed check), so a live speed nudge while a preset stays selected needs
# its own comparison.
_last_full_reassert_at = 0.0  # time.time() of the last periodic forced full resend -- see config.
# ACCENT_REASSERT_INTERVAL_SECONDS' comment for why this exists (self-heals a WLED-side reset that
# _try_find_and_claim()'s reconnect-triggered reset can't see).

# Btn9 feature-select confirmation flash (inputs/gamepad.py::
# handle_feature_select) and any future win/loss-style trigger -- mirrors
# drivers/wled_engine.py's own _flash_color/_flash_until pair, see flash()
# below for why this board doesn't need a per-frame repaint like that one.
_flash_color = None
_flash_until = 0.0

# Grading-hold tracking for _target_look() (2026-09-27) -- captured once
# per grading event rather than re-derived from state.quiz_locked/
# quiz_selected_index/factoid_correct_index every frame, since all three
# get reset the instant the next question loads (drivers/factoid_engine.py
# ::_apply_active_question()), well before this board is meant to let go
# of the grade color. See config.ACCENT_QUIZ_CELEBRATION_HOLD_SECONDS'
# comment for why this window is deliberately longer than (and independent
# of) the marquee/matrix's own QUIZ_CELEBRATION_HOLD_SECONDS/
# QUIZ_WRONG_ANSWER_HOLD_SECONDS.
_last_captured_grade_at = 0.0  # state.quiz_graded_at last captured, so a still-open grade isn't re-captured every frame
_grade_hold_until = 0.0  # time.time() deadline through which _target_look() should keep showing the grade color
_grade_was_correct = False  # captured alongside the two above


def _resolve_dj_color():
    """Same color state.accent_color_index resolves to everywhere else on
    the rig (drivers/lighting_engine.py::_current_color()'s own DMX-scoped
    counterpart), with the three dedicated-emitter looks (white/amber/uv
    lamp) substituted for a visible RGB approximation -- see
    config.ACCENT_DEDICATED_EMITTER_RGB's comment for why those can't just
    be used as-is."""
    return _palette_rgb(state.accent_color_index)


def _palette_rgb(color_index):
    color = config.DJ_COLOR_PALETTE[color_index % len(config.DJ_COLOR_PALETTE)]
    if color.white or color.amber or color.uv:
        return config.ACCENT_DEDICATED_EMITTER_RGB.get(color.name, (255, 255, 255))
    return (color[0], color[1], color[2])


def _rgb_from_int(v):
    return ((v >> 16) & 255, (v >> 8) & 255, v & 255)


def _slot_colors(auto_rgb):
    """The two colors a raw effect is sent with: slot 1 "Fx" and slot 2 "Bg".
    The board used to be told only slot 1, so slot 2 kept whatever it last
    had (a preset's leftovers) and could equal slot 1 -- an effect between
    two identical colors shows nothing. Both are now always sent: Fx = the
    operator's custom pick else the auto swatch; Bg = custom else black. If
    they would still look alike, Bg falls back to black (white if Fx is dark)."""
    fx = _rgb_from_int(state.accent_fx_rgb) if state.accent_fx_rgb >= 0 else tuple(auto_rgb)
    bg = _rgb_from_int(state.accent_bg_rgb) if state.accent_bg_rgb >= 0 else (0, 0, 0)
    if sum(abs(a - b) for a, b in zip(fx, bg)) < config.ACCENT_COLOR_MIN_DISTANCE:
        bg = (0, 0, 0) if sum(fx) >= config.ACCENT_COLOR_MIN_DISTANCE else (255, 255, 255)
    return fx, bg


def _target_look():
    """Returns the (fx, r, g, b, sx, r2, g2, b2, pal, tt) this board should
    currently be showing, mirroring drivers/wled_engine.py::update()'s own
    show-phase dispatch so the accent strip reads as part of the same show
    rather than an independently-run afterthought. r2/g2/b2 are a secondary
    color (WLED's col[1] slot) -- None for every look that doesn't need one,
    which is most of them. pal is WLED's own "pal" (palette) id -- 0
    ("Default", i.e. no override -- the effect renders straight off col)
    for every look here except the plain DJ-color one at the bottom, which
    is the only one a per-song gradient-palette choice (2026-09-26,
    state.accent_palette_index) applies to. tt is a one-shot WLED "tt"
    crossfade override (tenths of a second, None for the board's normal
    instant-cut default) -- only the celebration's green-to-white dissolve
    below uses it.

    When state.accent_sound_enabled is True, r/g/b come back None as a
    sentinel -- WLED's own AudioReactive effect (config.
    ACCENT_AUDIOREACTIVE_FX_ID) owns the visual once selected, so
    sync_to_show_state() sends only the fx pick once rather than fighting
    it with a col/sx override every frame. Real-world payoff depends on
    this board's analog-input hardware actually being wired up (2026-09-17
    session, GPIO36) -- until then this selects the effect but it has no
    live signal to react to."""
    global _last_captured_grade_at, _grade_hold_until, _grade_was_correct
    state.accent_colors_sent = None  # set again only by the raw DJ-color look at the bottom
    from drivers import pitch_demo
    if pitch_demo.active():
        fx, r, g, b, sx = pitch_demo.outline_look(time.time())   # Pitch Demo (drivers/pitch_demo.py)
        return (fx, r, g, b, sx, None, None, None, 0, None)
    if state.show_phase == "live":
        # Cliffhanger (2026-12-17, operator): outline animation off while no song plays, solid yellow
        # while the climber climbs; the normal look comes back when a song starts.
        from drivers import cliffhanger_engine
        cliff = cliffhanger_engine.light_mode()
        if cliff == "yellow":
            r, g, b, _amber = config.SHOW_PRACTICE_DMX_YELLOW
            return (config.ACCENT_FX_SOLID, r, g, b, state.accent_speed, None, None, None, 0, None)
        if cliff == "dark":
            return (config.ACCENT_FX_SOLID, 0, 0, 0, state.accent_speed, None, None, None, 0, None)
    if state.show_phase in ("setup", "countdown", "dark"):
        # Show hasn't started (or is sitting in the deliberate silent
        # "dark"/waiting pause between "Start Game" and the operator
        # cueing the intro, see drivers/show_engine.py::enter_dark()) --
        # keep the outline strip fully off rather than showing whatever DJ
        # color/theme happened to be selected the last time the show ran
        # (2026-09-27 request), same phases drivers/wled_engine.py's own
        # marquee already blanks for. Exception: in the panel menu, the
        # strip glows the colour of the arcade button being held (the LED
        # panels themselves are one colour).
        if state.show_phase == "setup":
            from drivers import panel_menu
            held = panel_menu.held()
            if held:
                r, g, b = config.MENU_OUTLINE_COLORS[held]
                # tt 1 = snaps on (0.1s) even for a quick tap; release fades out normally
                return (config.ACCENT_FX_SOLID, r, g, b, state.accent_speed, None, None, None, 0, 1)
        return (config.ACCENT_FX_SOLID, 0, 0, 0, state.accent_speed, None, None, None, 0, None)
    if state.show_phase == "intro":
        # Show open (2026-10-14, timings in config.SHOW_INTRO_*): dark until
        # the twinkle beat, then WLED's "Puddles" effect (brightness ramps
        # via _intro_brightness()), and once it has faded back out a steady
        # white. All brightness motion rides on the "bri" channel, so each
        # look change happens at (near) zero brightness and never pops.
        el = time.time() - state.show_phase_started_at
        if el < config.SHOW_INTRO_TWINKLE_START_SECONDS:
            return (config.ACCENT_FX_SOLID, 0, 0, 0, state.accent_speed, None, None, None, 0, None)
        if el < config.SHOW_INTRO_FADE_OUT_AT_SECONDS + config.SHOW_INTRO_FADE_OUT_SECONDS:
            return (config.ACCENT_FX_PUDDLES, 255, 255, 255, config.SHOW_INTRO_PUDDLES_SPEED,
                    None, None, None, config.SHOW_INTRO_PUDDLES_PALETTE, None)
        return (config.ACCENT_FX_SOLID, 255, 255, 255, state.accent_speed, None, None, None, 0, None)
    if (state.mode == state.MODE_GAME and state.quiz_locked and not state.quiz_players
            and state.factoid_choices and state.quiz_graded_at
            and state.quiz_graded_at != _last_captured_grade_at):
        # A fresh grade just landed -- capture it once (see the module-level
        # comment above _last_captured_grade_at for why this can't just be
        # re-derived from state every frame the way it used to be).
        _last_captured_grade_at = state.quiz_graded_at
        _grade_was_correct = (state.quiz_selected_index == state.factoid_correct_index
                               or state.round_timed_out)
        hold = (config.ACCENT_QUIZ_CELEBRATION_HOLD_SECONDS if _grade_was_correct
                else config.ACCENT_QUIZ_WRONG_HOLD_SECONDS)
        _grade_hold_until = state.quiz_graded_at + hold
    if state.mode == state.MODE_GAME and time.time() < _grade_hold_until:
        # Follow-up-question grading result (2026-09-20 request, hold
        # windows decoupled 2026-09-27 -- see config.
        # ACCENT_QUIZ_CELEBRATION_HOLD_SECONDS' comment): a distinct
        # right/wrong cue on the outline strip that's meant to keep
        # "basking" the room in the grade color past the point the
        # marquee/matrix have already moved on to the stats page or the
        # next question.
        if _grade_was_correct:
            elapsed = time.time() - _last_captured_grade_at
            if elapsed < config.ACCENT_QUIZ_CELEBRATION_SOLID_SECONDS:
                # Flat solid bright green -- a Sparkle+ twinkle was tried
                # here first and confirmed live to read as bad static, not
                # a nice twinkle, so this is deliberately plain instead.
                return (config.ACCENT_FX_SOLID, 0, 200, 0, state.accent_speed,
                        None, None, None, 0, None)
            # One-shot crossfade to white via WLED's own "tt" transition
            # override -- a nice dissolve rather than a hard cut.
            return (config.ACCENT_FX_SOLID, 255, 255, 255, state.accent_speed, None, None, None, 0,
                    config.ACCENT_QUIZ_CELEBRATION_DISSOLVE_TT_DS)
        return (config.ACCENT_FX_BLINK, 255, 0, 0, state.accent_speed,
                None, None, None, 0, None)  # solid blinking red
    if state.mode != state.MODE_DJ or state.price_game_active:
        # Same condition drivers/wled_engine.py::update() uses for its own
        # game-chase white pattern -- covers Price Game's white-lights
        # window and Quiz/other non-DJ modes with the same simple white
        # solid look, rather than inventing a second white-trigger rule.
        return (config.ACCENT_FX_SOLID, 255, 255, 255, state.accent_speed,
                None, None, None, 0, None)  # Solid, white
    story_pos = oz_story.position()
    if story_pos is not None:
        fx, r, g, b, sx, r2, g2, b2 = oz_story.outline_look(story_pos)
        return (fx, r, g, b, sx, r2, g2, b2, 0, None)
    if state.accent_preset_id in config.ACCENT_AUDIOREACTIVE_PRESETS:
        # A tuned sound-reactive preset beats the bare-GEQ checkbox below
        # (see config.ACCENT_AUDIOREACTIVE_PRESETS).
        return ("preset", state.accent_preset_id, state.accent_preset_color_index)
    if state.accent_sound_enabled:
        return (config.ACCENT_AUDIOREACTIVE_FX_ID, None, None, None, None, None, None, None, 0, None)
    if state.accent_preset_id >= 0:
        # Per-song WLED saved preset (2026-09-25) -- a distinct tuple shape
        # so _last_sent_look can never mistake it for a raw-effect look.
        return ("preset", state.accent_preset_id, state.accent_preset_color_index)
    # state.accent_theme_index is a direct WLED effect ID (index into
    # config.ACCENT_EFFECT_NAMES) since 2026-09-18 -- no longer routed
    # through a curated subset mapping, see that list's header comment.
    fx = (state.accent_theme_index if 0 <= state.accent_theme_index < len(config.ACCENT_EFFECT_NAMES)
          else config.ACCENT_FX_SOLID)
    r, g, b = _resolve_dj_color()
    gradient_mode = state.accent_gradient_mode
    if gradient_mode == "rainbow":
        fx = config.ACCENT_FX_RAINBOW
    elif gradient_mode in ("adjacent", "complementary") and state.accent_fx_rgb < 0:
        degrees = 30 if gradient_mode == "adjacent" else 180
        r, g, b = color_utils.hue_shift(r, g, b, degrees)
    (r, g, b), (r2, g2, b2) = _slot_colors((r, g, b))
    state.accent_colors_sent = ((r, g, b), (r2, g2, b2))
    # Gradient palette (2026-09-26): a per-song alternative to the flat
    # r/g/b swatch above -- WLED renders the effect through the palette's
    # own blended colors instead. -1 (none) falls back to plain col, same
    # sentinel convention as accent_preset_id.
    pal = (state.accent_palette_index
           if 0 <= state.accent_palette_index < len(config.ACCENT_PALETTE_NAMES) else 0)
    return (fx, r, g, b, state.accent_speed, r2, g2, b2, pal, None)


# ------------------------------------------------------------
# Song-change transition styles (2026-10-03). The board runs WLED 16, whose
# state has a global blending style "bs" (wled00/FX.h TRANSITION_*) used for
# every look change over the current "transition" time. The operator picks
# one style for normal song changes and one for medley hook changes; it is
# applied only to the first look change within ACCENT_STYLED_WINDOW_S of a
# new track, so dragging a color or effect while editing never wipes/flashes.
# Board defaults (Fade, ACCENT_DEFAULT_TRANSITION_DS) are restored right
# after. Per-song WLED presets that saved their own "bs"/"transition" may
# override the style for that song -- WLED applies a preset's own values.
# ------------------------------------------------------------
TRANSITION_STYLES = [  # (key, remote label, WLED "bs" or None)
    ("dissolve", "Dissolve (board default)", None),
    ("cut", "Hard cut", None),
    ("flash", "Flash white", None),
    ("wipe_fwd", "Wipe →", 2),
    ("wipe_rev", "Wipe ←", 3),
    ("push_fwd", "Push →", 16),
    ("push_rev", "Push ←", 17),
    ("outside_in", "Outside-in", 4),
    ("inside_out", "Inside-out", 5),
    ("fairy", "Fairy dust", 1),
]
_STYLE_BS = {k: bs for k, _, bs in TRANSITION_STYLES}
_trans_opts = {"mtime": None, "data": None}
_seen_track = None
_track_changed_at = 0.0
_track_styled = True          # the current track's styled transition already ran (or none due)
_transition_restore_at = 0.0  # when to put the board back on its default fade
_flash_fade_pending = False   # flash style: next look send fades in from white
_preview = None               # (style, phase_until, back) while the remote's Preview runs


def _transition_path():
    import os
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        config.ACCENT_TRANSITION_FILE)


def transition_options():
    """{"song": key, "medley": key} -- the remote's two transition pickers."""
    import os
    path = _transition_path()
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    if mtime != _trans_opts["mtime"] or _trans_opts["data"] is None:
        data = {}
        if mtime is not None:
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = {}
        _trans_opts["data"], _trans_opts["mtime"] = data, mtime
    d = _trans_opts["data"]
    song = d.get("song", config.ACCENT_SONG_TRANSITION_DEFAULT)
    medley = d.get("medley", config.ACCENT_MEDLEY_TRANSITION_DEFAULT)
    return {"song": song if song in _STYLE_BS else "dissolve",
            "medley": medley if medley in _STYLE_BS else "dissolve"}


def set_transition_options(song=None, medley=None):
    import os
    cur = transition_options()
    for slot, val in (("song", song), ("medley", medley)):
        if val is not None:
            if val not in _STYLE_BS:
                raise ValueError("unknown transition style: %s" % val)
            cur[slot] = val
    path = _transition_path()
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cur, f, indent=1)
    os.replace(path + ".tmp", path)
    _trans_opts["data"], _trans_opts["mtime"] = cur, os.path.getmtime(path)
    return cur


def preview_transition(style):
    """Remote's Preview button: transition into plain white with `style`,
    hold, then transition back with the same style -- shows which way the
    wipes run on the real strip."""
    global _preview
    if style not in _STYLE_BS:
        raise ValueError("unknown transition style: %s" % style)
    _preview = (style, time.time() + config.ACCENT_PREVIEW_HOLD_S, False)


def _begin_styled(style, now):
    """Sends what must precede the look change for `style`. Returns False
    for "flash", whose look send is deferred until the white has shown."""
    global _flash_until, _flash_fade_pending, _transition_restore_at, _last_sent_look, _last_sent_bri
    if style == "flash":
        _send({"bri": 255, "tt": 0,
               "seg": _with_segment_reset({"fx": config.ACCENT_FX_SOLID, "col": [[255, 255, 255]]})})
        _flash_until = now + config.ACCENT_FLASH_WHITE_S
        _flash_fade_pending = True
        _last_sent_look = None
        _last_sent_bri = None
        return False
    ds = 0 if style == "cut" else (config.ACCENT_MEDLEY_TRANSITION_DS if state.medley_active
                                   else config.ACCENT_STYLED_TRANSITION_DS)
    _send({"bs": _STYLE_BS[style] or 0, "transition": ds})
    _transition_restore_at = now + ds / 10.0 + 1.0
    return True


def _styled_transition_due(look, now):
    """The style to use for this look change, or None for a plain send."""
    global _track_styled
    if _preview is not None:
        return _preview[0]
    if _track_styled or _last_sent_look is None or now - _track_changed_at > config.ACCENT_STYLED_WINDOW_S:
        return None
    if (state.show_phase in ("setup", "countdown", "dark", "intro") or state.mode != state.MODE_DJ
            or state.price_game_active):
        return None
    _track_styled = True
    opts = transition_options()
    style = opts["medley"] if state.medley_active else opts["song"]
    return None if style == "dissolve" else style


def _note_track_change(now):
    global _seen_track, _track_changed_at, _track_styled
    path = state.now_playing_path
    if path != _seen_track:
        _seen_track = path
        _track_changed_at = now
        _track_styled = False


def _intro_brightness():
    """Outline strip brightness (1-255) for the show open, from
    config.SHOW_INTRO_*: ramps up with the puddles (10-14s), holds, ramps
    down from 15s, then ramps up again to the steady-white level. Never 0
    -- WLED treats bri 0 as "off", and a look change at 1 is invisible."""
    c = config
    el = time.time() - state.show_phase_started_at
    white = c.SHOW_INTRO_WHITE_BRIGHTNESS * 255.0
    if el < c.SHOW_INTRO_TWINKLE_START_SECONDS:
        level = 1.0
    elif el < c.SHOW_INTRO_TWINKLE_FULL_SECONDS:
        level = 1.0 + 254.0 * (el - c.SHOW_INTRO_TWINKLE_START_SECONDS) / (
            c.SHOW_INTRO_TWINKLE_FULL_SECONDS - c.SHOW_INTRO_TWINKLE_START_SECONDS)
    elif el < c.SHOW_INTRO_FADE_OUT_AT_SECONDS:
        level = 255.0
    elif el < c.SHOW_INTRO_FADE_OUT_AT_SECONDS + c.SHOW_INTRO_FADE_OUT_SECONDS:
        level = 255.0 - 254.0 * (el - c.SHOW_INTRO_FADE_OUT_AT_SECONDS) / c.SHOW_INTRO_FADE_OUT_SECONDS
    else:
        up = min(1.0, (el - c.SHOW_INTRO_FADE_OUT_AT_SECONDS - c.SHOW_INTRO_FADE_OUT_SECONDS)
                 / c.SHOW_INTRO_WHITE_FADE_UP_SECONDS)
        level = 1.0 + (white - 1.0) * up
    return max(1, min(255, int(round(level))))


_intro_bri_sent_at = 0.0


def sync_to_show_state():
    """Call once per frame from main.py (mirrors wled_engine.update()'s own
    per-frame call shape) -- cheap no-op unless the target look actually
    changed since the last call, so this doesn't spam the board with
    redundant JSON every frame the way a raw pixel push would need to.
    Does nothing while a manual movie-chase test (set_movie_chase()) is
    active, or while a flash() confirmation is still showing; resume_auto_
    sync() (or another set_movie_chase() call) clears the former, the
    latter clears on its own once _flash_until passes.

    Brightness (state.accent_brightness) is checked independently of the
    look, on every call -- so nudging the live brightness slider takes
    effect on the very next frame even if nothing else about the look
    changed. A look change also forces a brightness resend (see
    _last_sent_bri reset below): loading a WLED preset applies that
    preset's own saved brightness, silently overriding whatever the
    operator last set, so the override has to be reasserted right after.

    Also periodically forces a full resend regardless of whether the
    computed look appears unchanged -- see config.
    ACCENT_REASSERT_INTERVAL_SECONDS' comment for why (a WLED-side reset
    this module has no way to detect directly)."""
    global _last_sent_look, _pending_override, _last_sent_bri, _last_sent_preset_speed, \
        _preset_segments_active, _last_full_reassert_at, _preview, _flash_fade_pending, _transition_restore_at
    now = time.time()
    _note_track_change(now)
    global _blackout_sent
    if state.lights_out:
        if not _blackout_sent and available():
            _send({"on": False, "tt": 0})
            _blackout_sent = True
        return
    if _blackout_sent:
        _blackout_sent = False
        _send({"on": True, "tt": 0})
        _last_sent_look = None  # full resend of the look + brightness
        _last_sent_bri = None
    global _story_bolts
    sp = oz_story.position(now)
    if sp is None:
        _story_bolts = 0
    else:
        n = oz_story.bolt_index(sp)
        if n > _story_bolts and oz_story.lightning(sp) > 0.5:
            flash(255, 255, 255, 0.12)   # lightning strike (drivers/oz_story.py)
        _story_bolts = n
    if now < _flash_until:
        return
    if _manual_override is not None or not available():
        return
    if _transition_restore_at and now >= _transition_restore_at and _preview is None:
        _send({"bs": 0, "transition": config.ACCENT_DEFAULT_TRANSITION_DS})
        _transition_restore_at = 0.0
    if now - _last_full_reassert_at >= config.ACCENT_REASSERT_INTERVAL_SECONDS:
        _last_sent_look = None
        _last_sent_bri = None
        _last_sent_preset_speed = None
        # Deliberately NOT forcing _preset_segments_active = True here (as
        # this cycle originally did) -- that made every periodic reassert
        # of a raw look go through _with_segment_reset()'s ~16-segment
        # cleanup payload instead of the normal single-segment one, and
        # that payload is too large for the board's serial input buffer:
        # it's silently dropped, _last_sent_look still gets updated as if
        # it had sent, and the strip freezes until the next cycle repeats
        # the same failure -- confirmed live 2026-09-25 (small payloads --
        # bri, movie-chase, next-effect -- kept working over serial the
        # whole time; only this oversized one never reached the board).
        # _preset_segments_active is still set True by the paths that
        # actually need the cleanup (_send_preset(), _try_find_and_claim()
        # after a reconnect), just no longer on every 30s tick regardless.
        _last_full_reassert_at = now
    if _pending_override is not None and now >= _pending_override[0]:
        _send(_pending_override[1])
        _pending_override = None
    look = _target_look()
    preview_style, preview_back = None, False
    if _preview is not None:
        preview_style, until, preview_back = _preview
        if not preview_back and now < until:
            look = ("preview",)
        elif not preview_back:
            _preview = (preview_style, 0.0, True)
            preview_back = True
    if look != _last_sent_look:
        if _flash_fade_pending:
            # the white flash has shown -- fade from it into the new look
            _flash_fade_pending = False
            _send({"bs": 0, "transition": config.ACCENT_FLASH_FADE_DS})
            _transition_restore_at = now + config.ACCENT_FLASH_FADE_DS / 10.0 + 1.0
        else:
            style = preview_style or _styled_transition_due(look, now)
            if style is not None and not _begin_styled(style, now):
                return  # flash: the look itself goes out once the white has shown
        if preview_back:
            _preview = None
        _pending_override = None  # a look change supersedes any not-yet-sent override for the old one
        if look[0] == "preview":
            _send({"seg": _with_segment_reset({"fx": config.ACCENT_FX_SOLID, "col": [[255, 255, 255]],
                                               **_raw_geometry()})})
        elif look[0] == "preset":
            _send_preset(look[1], look[2])
        else:
            fx, r, g, b, sx, r2, g2, b2, pal, tt = look
            if r is None:  # accent_sound_enabled sentinel -- select the effect once, nothing else
                seg = {"fx": fx}
            elif r2 is None:
                seg = {"fx": fx, "col": [[r, g, b]], "sx": sx, "pal": pal}
            else:
                seg = {"fx": fx, "col": [[r, g, b], [r2, g2, b2]], "sx": sx, "pal": pal}
            seg.update(_raw_geometry())
            payload = {"seg": _with_segment_reset(seg)}
            if tt is not None:
                # One-shot transition-time override (WLED JSON API "tt",
                # tenths of a second) -- applies only to this request, so
                # every other look change stays this board's normal instant
                # cut. See config.ACCENT_QUIZ_CELEBRATION_DISSOLVE_TT_DS.
                payload["tt"] = tt
            if state.show_phase == "intro":
                # Same payload as the look so a new effect never shows for
                # a frame at whatever brightness the board had before.
                payload["bri"] = _intro_brightness()
                payload["tt"] = 0
            _send(payload)
        _last_sent_look = look
        _last_sent_bri = None  # force the brightness check below to resend -- see docstring
    elif look[0] == "preset":
        # Preset unchanged since last frame -- a color-override change would have shown up as a different
        # look tuple above (color_index is part of it) and already been handled, so this only needs to catch
        # a live speed nudge, sent straight away (no ACCENT_PRESET_OVERRIDE_DELAY_SECONDS wait -- that delay
        # exists only for the color overlay racing a fresh preset *load*, not for tweaking an already-settled
        # one). Narrow edge case: nudging speed within that same delay window of a fresh preset load can let
        # the still-pending initial-load payload (captured at the old speed) land after this one and silently
        # revert the board to the stale value -- self-corrects on the next speed touch, not worth the extra
        # bookkeeping to close.
        sx = max(0, min(255, state.accent_speed))
        if sx != _last_sent_preset_speed and look[1] in config.ACCENT_AUDIOREACTIVE_PRESETS:
            _last_sent_preset_speed = sx  # tuned preset: ignore the speed slider
        elif sx != _last_sent_preset_speed:
            targets = sorted({0, *(config.ACCENT_PRESET_OVERRIDE_TARGETS.get(look[1]) or [])})
            _send({"seg": [{"id": sid, "sx": sx} for sid in targets]})
            _last_sent_preset_speed = sx
    global _intro_bri_sent_at
    if state.show_phase == "intro":
        # Scripted ramps (see _intro_brightness()): changes go out at most
        # ~12/s, instantly (tt 0), rather than one serial write per frame.
        bri = _intro_brightness()
        if bri != _last_sent_bri and now - _intro_bri_sent_at >= 0.08:
            _send({"bri": bri, "tt": 0})
            _last_sent_bri = bri
            _intro_bri_sent_at = now
        return
    bri = max(0, min(255, state.accent_brightness))
    if bri != _last_sent_bri:
        _send({"bri": bri})
        _last_sent_bri = bri


def view_state(now=None):
    """What the outline strip should be showing right now, for the practice
    rig's TV view (graphics/rig_view.py), which has no WLED board to run the
    effect. Returns {"kind", "c1", "c2", "bri", "speed", "label"}: kind is
    "off", "solid", "blink", "rainbow", "motion" (any other effect, drawn as
    c1 moving over c2) or "audio" (sound-reactive). A saved WLED preset's own
    colours live on the board, so a preset is drawn in the song's colour."""
    now = time.time() if now is None else now
    off = {"kind": "off", "c1": (0, 0, 0), "c2": (0, 0, 0), "bri": 0, "speed": 128, "label": "off"}
    if state.lights_out:
        return off
    if now < _flash_until and _flash_color is not None:
        return {"kind": "solid", "c1": _flash_color, "c2": (0, 0, 0), "bri": 255, "speed": 128, "label": "flash"}
    look = _target_look()
    bri = _intro_brightness() if state.show_phase == "intro" else max(0, min(255, state.accent_brightness))
    speed = max(0, min(255, state.accent_speed))
    if look[0] == "preset":
        rgb = _palette_rgb(look[2]) if look[2] >= 0 else _resolve_dj_color()
        kind = "audio" if look[1] in config.ACCENT_AUDIOREACTIVE_PRESETS else "motion"
        return {"kind": kind, "c1": rgb, "c2": (0, 0, 0), "bri": bri, "speed": speed,
                "label": f"preset {look[1]}"}
    fx, r, g, b, sx, r2, g2, b2, _pal, _tt = look
    name = config.ACCENT_EFFECT_NAMES[fx] if 0 <= fx < len(config.ACCENT_EFFECT_NAMES) else f"fx {fx}"
    if r is None:
        return {"kind": "audio", "c1": _resolve_dj_color(), "c2": (0, 0, 0), "bri": bri, "speed": speed,
                "label": name}
    c1 = (r, g, b)
    c2 = (r2, g2, b2) if r2 is not None else (0, 0, 0)
    if fx == config.ACCENT_FX_SOLID:
        if not any(c1):
            return off
        kind = "solid"
    elif fx == config.ACCENT_FX_BLINK:
        kind = "blink"
    elif fx in (config.ACCENT_FX_RAINBOW, config.ACCENT_FX_THEATER_RAINBOW):
        kind = "rainbow"
    elif fx == config.ACCENT_FX_PUDDLES:
        kind = "audio"
    else:
        kind = "motion"
    return {"kind": kind, "c1": c1, "c2": c2, "bri": bri, "speed": sx if sx is not None else speed,
            "label": name}


def _raw_geometry():
    """Offset / mirror / reverse every raw look is sent with (config.ACCENT_SEGMENT_*),
    matching the Megablinds preset, instead of whatever the board last had."""
    return {"of": config.ACCENT_SEGMENT_OFFSET, "mi": config.ACCENT_SEGMENT_MIRROR,
            "rev": config.ACCENT_SEGMENT_REVERSE}


def _with_segment_reset(seg):
    """Returns the "seg" value for a raw (non-preset) look: `seg` as-is
    normally, or -- right after a preset may have split the strip into
    several segments -- a list that applies `seg` to one full-length
    segment 0 and deletes the rest, so the raw look covers the whole strip
    instead of only whichever segment happens to be selected. See
    config.ACCENT_SEGMENT_RESET_STOP's comment for the geometry."""
    global _preset_segments_active
    if not _preset_segments_active:
        return seg
    _preset_segments_active = False
    return ([dict(seg, id=0, start=0, stop=config.ACCENT_SEGMENT_RESET_STOP, sel=True)]
            + [{"id": i, "stop": 0} for i in range(1, config.ACCENT_SEGMENT_RESET_MAX_ID)])


def _send_preset(preset_id, color_index):
    """Loads one of the board's own saved WLED presets (config.
    ACCENT_PRESETS), applying the current state.accent_speed to its known
    segments and optionally recoloring its config.
    ACCENT_PRESET_OVERRIDE_TARGETS segments to a DJ_COLOR_PALETTE entry.
    WLED applies "ps" asynchronously and drops the rest of that request, so
    neither can ride along in the same payload -- both are queued in
    _pending_override, combined into one follow-up request, for
    sync_to_show_state() to send once config.
    ACCENT_PRESET_OVERRIDE_DELAY_SECONDS have passed (and _send()'s single
    pending slot means it couldn't just be two back-to-back _send() calls
    either; the second would overwrite the first).

    Segment 0 always exists on every preset (it's the strip's base
    segment); ACCENT_PRESET_OVERRIDE_TARGETS' segments are added on top for
    presets that have them (Fire1/Fire2's 1-3). Presets with segments
    outside that set (e.g. Neon lust's un-catalogued extra zones) only get
    the speed applied to the segments this module actually knows about --
    see config.ACCENT_PRESET_OVERRIDE_TARGETS' header comment."""
    global _pending_override, _preset_segments_active, _last_sent_preset_speed
    _send({"ps": preset_id})
    _preset_segments_active = True
    if preset_id in config.ACCENT_AUDIOREACTIVE_PRESETS:
        # Sound-reactive presets keep their own tuned speed/colors untouched.
        _last_sent_preset_speed = max(0, min(255, state.accent_speed))
        return
    sx = max(0, min(255, state.accent_speed))
    targets = config.ACCENT_PRESET_OVERRIDE_TARGETS.get(preset_id)
    speed_targets = sorted({0, *(targets or [])})
    seg_payload = [{"id": sid, "sx": sx} for sid in speed_targets]
    if color_index >= 0 and targets:
        r, g, b = _palette_rgb(color_index)
        for entry in seg_payload:
            if entry["id"] in targets:
                entry["col"] = [[r, g, b]]
    _pending_override = (time.time() + config.ACCENT_PRESET_OVERRIDE_DELAY_SECONDS, {"seg": seg_payload})
    _last_sent_preset_speed = sx


def flash(r, g, b, duration=None):
    """Brief solid-color override on the outline strip, taking priority
    over sync_to_show_state()'s normal per-frame polling -- mirrors
    drivers/wled_engine.py's flash() but for this board's JSON/effect-
    driven control instead of a raw pixel push. Unlike that one, this
    board doesn't need a per-frame repaint while flashing (WLED holds a
    Solid color on its own once set), so one send on trigger is enough;
    the expiry just marks when sync_to_show_state() should resume normal
    polling. Self-expiring; nothing needs to explicitly turn it back off."""
    global _flash_color, _flash_until, _last_sent_look
    if not available():
        if config.PRACTICE_RIG:  # no board: the TV rig view still shows the flash
            _flash_color = (r, g, b)
            _flash_until = time.time() + (duration if duration is not None else config.DJ_FEATURE_FLASH_SECONDS)
        return
    _flash_color = (r, g, b)
    _flash_until = time.time() + (duration if duration is not None else config.DJ_FEATURE_FLASH_SECONDS)
    _send({"seg": _with_segment_reset({"fx": config.ACCENT_FX_SOLID, "col": [[r, g, b]]})})
    _last_sent_look = None  # force a real resend once the flash expires, rather than trusting a stale comparison


def set_movie_chase(all_panels):
    """Manual bring-up/artist-testing control (2026-09-15) -- forces WLED's
    built-in Theater Chase effect (config.ACCENT_FX_THEATER), the same
    "movie marquee" bulb-chase look as drivers/wled_engine.py's Simon
    top-strip pattern, either across the whole strip or just
    config.ACCENT_TOP_SEGMENT_LED_COUNT pixels of it. Suspends
    sync_to_show_state() until resume_auto_sync() is called -- this is a
    deliberate override for evaluating the effect, not part of the normal
    per-song rotation (see config.ACCENT_TOP_SEGMENT_LED_COUNT's comment:
    the top/all split is a guess pending the strip's real segment layout,
    so this is also the way to actually go look at it and confirm).
    Returns False if the link isn't available."""
    global _manual_override, _last_sent_look
    if not available():
        return False
    _manual_override = "top" if all_panels is False else "all"
    if all_panels:
        _send({"seg": {"id": 0, "start": 0, "stop": config.ACCENT_TOTAL_LEDS,
                        "fx": config.ACCENT_FX_THEATER, "col": [[255, 255, 255]], **_raw_geometry()}})
    else:
        top = config.ACCENT_TOP_SEGMENT_LED_COUNT
        _send({"seg": [
            {"id": 0, "start": 0, "stop": top,
             "fx": config.ACCENT_FX_THEATER, "col": [[255, 255, 255]]},
            {"id": 1, "start": top, "stop": config.ACCENT_TOTAL_LEDS,
             "fx": config.ACCENT_FX_SOLID, "on": False},
        ]})
    _last_sent_look = None  # force sync_to_show_state() to re-send once resumed, rather than trusting a stale comparison
    return True


def resume_auto_sync():
    """Clears set_movie_chase()'s manual override so sync_to_show_state()
    resumes following the current DJ color/theme (or Price Game white-out)
    on the very next frame."""
    global _manual_override
    _manual_override = None


def set_orchestrator_enabled(enabled):
    """Remote-panel "disconnect" toggle (2026-09-25): lets the operator
    stop this show from sending the outline board *anything* -- auto-sync,
    grading flash, and the manual bring-up buttons alike, all funneled
    through _send()'s own check of state.accent_orchestrator_enabled --
    while the rest of the show keeps running normally, so presets can be
    designed live against music directly in WLED's own app without this
    module fighting the operator over it.

    Re-enabling resets _last_sent_look to force sync_to_show_state() to
    resend the current target look on the very next frame rather than
    trusting a comparison against whatever was last computed while
    disabled -- the board's actual state may have drifted from that in
    the meantime (that's the whole point of the toggle), so a stale match
    there would otherwise leave the board showing whatever the operator
    left it on instead of snapping back under show control. For the same
    reason the operator may have left the strip split into several
    segments, so the next raw look collapses it back to one first (see
    _with_segment_reset())."""
    global _last_sent_look, _preset_segments_active
    state.accent_orchestrator_enabled = enabled
    if enabled:
        _last_sent_look = None
        _preset_segments_active = True


def _send(payload):
    """Hands the JSON payload off to _sender_loop's dedicated thread rather
    than writing here directly -- see that function's docstring for why.
    Binds the frame to whichever specific link instance is current right
    now (read under _lock, same convention every other _link access in
    this module uses), so a write that's still stuck blocking when a
    reconnect later replaces _link can't be confused with the new
    connection -- same pattern drivers/wled_engine.py's own serial sender
    already uses.

    Single choke point for every outbound write this module makes
    (auto-sync, grading flash, and the manual bring-up buttons alike) --
    state.accent_orchestrator_enabled being False short-circuits all of
    them here rather than needing a guard at each call site, so the
    "disconnect" toggle in the remote panel actually means nothing further
    reaches the board, letting the operator drive it directly from WLED's
    own app (e.g. to design presets live against music) without this show
    fighting them over it."""
    if not state.accent_orchestrator_enabled:
        return
    with _lock:
        link = _link
    if link is None:
        return
    frame = (json.dumps(payload) + "\n").encode("utf-8")
    _send_queue.put((link, frame))


def _fail_send_link(link, error):
    """Shared teardown for a serial link that just failed a write, called
    from _sender_loop's own thread -- mirrors drivers/wled_engine.py's own
    _fail_serial_link(). Guards against clobbering a *different*, newer
    connection: _try_find_and_claim() runs on the scan thread and could in
    principle reconnect while a stale write from the old link is still
    unwinding here (e.g. it was blocked for a while before finally
    raising) -- only clear the shared _link if it's still pointing at the
    exact object that just failed."""
    global _link
    print(f"[ACCENT] Write failed, dropping link: {error}")
    device = link.port
    try:
        link.close()
    except Exception:
        pass
    serial_ports.release(device)
    with _lock:
        if _link is link:
            _link = None


def _sender_loop():
    """Runs forever on its own daemon thread, started once at import (only
    if pyserial is actually available -- see the guarded start call below).
    Moves the actual blocking serial write off whatever thread calls
    _send() -- critically, that includes FastAPI's request-handling
    threadpool (web/remote_server.py's /api/accent/* routes call _send()
    directly, as does the per-song sync from the main show loop) as well
    as the main loop's own per-frame sync_to_show_state() call.

    Added 2026-09-18 after a live report of the admin/player web panels
    going intermittently unresponsive during gameplay while the show
    itself kept running -- startup.log showed this board's serial
    connection reconnecting unusually often around the same time. Without
    a dedicated sender thread, a write that blocks in the kernel USB-
    serial driver (confirmed possible on this exact class of link --
    drivers/wled_engine.py's own history documents two full-minute
    main-loop freezes from precisely this gap before it got the same fix
    applied here) ties up whichever thread called _send() indefinitely;
    enough FastAPI worker threads stuck that way starves the whole web
    server even though uvicorn itself is still running.

    Drains a real queue (see _send_queue's comment) rather than a single
    overwritable slot -- every distinct payload _send() hands off gets
    written, in order, even when several land in the same tick."""
    while True:
        link, frame = _send_queue.get()
        try:
            link.write(frame)
        except (OSError, serial.SerialException) as e:
            _fail_send_link(link, e)


if _AVAILABLE:
    threading.Thread(target=_sender_loop, daemon=True, name="accent-serial-sender").start()


def _scan_loop():
    while not _stop_scanning.is_set():
        if _link is None:
            _try_find_and_claim()
        _stop_scanning.wait(_RESCAN_INTERVAL_S)


def _try_find_and_claim():
    global _link, _last_sent_look, _last_sent_bri, _last_sent_preset_speed, _preset_segments_active
    for port in serial.tools.list_ports.comports():
        if (port.vid, port.pid) not in config.ESP32_USB_SERIAL_VID_PIDS:
            continue
        if serial_ports.held_by(port.device) is not None:
            continue
        if serial_ports.other_owner(port, "accent_engine"):
            continue  # proven to be another module's board (2026-11-06)
        # Claim BEFORE opening -- see init()'s docstring for why this
        # ordering is the actual fix, not just a style choice.
        serial_ports.hold(port.device, "accent_engine")
        link = _open_and_probe(port.device)
        if link is None:
            serial_ports.release(port.device)
            continue
        with _lock:
            _link = link
        # A (re)connect here can mean the BOARD itself just reset (brief
        # power/USB glitch, or a WLED crash/reboot) rather than only the Pi
        # app restarting -- and WLED reloads its own saved boot preset on
        # power-up (config.ACCENT_PRESETS' boot entry, confirmed live as
        # preset 6/GreenDefault), silently overwriting whatever look this
        # module last sent. Without this reset, sync_to_show_state() would
        # keep comparing against its stale "last sent" cache, see no
        # change, and never resend -- leaving the board stuck on the boot
        # preset until the operator happens to pick a genuinely different
        # look. Same reasoning as set_orchestrator_enabled(True)'s reset,
        # just for a different disconnect/reconnect trigger. Real-world
        # symptom this fixes: 2026-09-25 report of the strip "stuck on
        # green default, no control except brightness" (brightness alone
        # still worked because its check compares against the OPERATOR'S
        # target value, not the board's actual state, so a new value on
        # the slider always looked like a real change and got sent).
        _last_sent_look = None
        _last_sent_bri = None
        _last_sent_preset_speed = None
        _preset_segments_active = True
        serial_ports.claim_identity(port.device, "accent_engine")
        print(f"[ACCENT] Connected over serial on {port.device} (confirmed by MAC).")
        return


_probe_fail_logged = {}


def _log_probe_failure(device, why):
    """Probe failures used to be completely silent; log them, but at most once a minute per port."""
    now = time.time()
    if now - _probe_fail_logged.get(device, 0.0) > 60.0:
        _probe_fail_logged[device] = now
        print(f"[ACCENT] Probe of {device}: {why}")


def _open_and_probe(device):
    """Opens `device` once, asks WLED for its info, and returns the
    still-open link if info.mac matches config.ACCENT_WLED_MAC --
    otherwise closes it and returns None. Never leaves a port open
    when it isn't actually this board; the caller releases the
    serial_ports hold in that case."""
    try:
        link = serial.Serial(device, baudrate=config.ACCENT_SERIAL_BAUD,
                              timeout=_PROBE_REPLY_WAIT_S, write_timeout=0.5,
                              dsrdtr=False, rtscts=False)
        link.dtr = False
        link.rts = False
        time.sleep(_PROBE_SETTLE_S)
        link.reset_input_buffer()
        # Opening the port RESETS the ESP32 (DTR/RTS auto-reset, seen as a
        # POWERON_RESET banner), and WLED then takes ~1.7s to answer (measured
        # 2026-10-01 -- it grows with presets/usermods). A single 0.8s ask-and-
        # read, as this used to be, fails every time once boot outlasts it,
        # and each failed probe re-opens (= resets) the board, so it never
        # gets claimed and just keeps rebooting into its own boot preset.
        # So: keep asking until a complete JSON line arrives or the budget
        # runs out; bail out early as soon as ANY board answers with a MAC.
        mac = None
        buf = b""
        deadline = time.time() + _PROBE_TOTAL_S
        while mac is None and time.time() < deadline:
            link.write(b'{"v":true}\n')
            time.sleep(_PROBE_REPLY_WAIT_S)
            buf = (buf + link.read(4096))[-16384:]
            for line in buf.decode("utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        parsed = json.loads(line)
                    except ValueError:
                        continue   # a fragment/garbled line -- keep reading
                    mac = parsed.get("info", {}).get("mac") if isinstance(parsed, dict) else None
                    if mac:
                        break
        if mac is None:
            _log_probe_failure(device, "no complete WLED reply within %.0fs" % _PROBE_TOTAL_S)
        if mac == config.ACCENT_WLED_MAC:
            print(f"[ACCENT] Board firmware: WLED {parsed['info'].get('ver')} (build {parsed['info'].get('vid')}), "
                  f"{parsed['info'].get('fxcount')} effects, state keys: {sorted(parsed.get('state', {}).keys())}")
            link.timeout = 1  # back to a normal read timeout for ongoing use, was _PROBE_REPLY_WAIT_S just for the probe
            return link
        link.close()
        return None
    except (OSError, serial.SerialException) as e:
        print(f"[ACCENT] Probe of {device} failed: {e}")
        return None
    except Exception as e:
        _log_probe_failure(device, f"{type(e).__name__}: {e}")
        return None
