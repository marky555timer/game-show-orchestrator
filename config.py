import os
import sys
import time


# ==========================================
# VERSION STAMP
# ==========================================
# Single source of truth is the VERSION file in the repo root (0.x until the
# first paid gig, which gets 1.0.0). APP_VERSION adds the short git hash
# (+dirty if edited) when git is available, e.g. "0.9.0+a1b2c3d".
def _load_app_version():
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        with open(os.path.join(here, "VERSION"), encoding="utf-8") as f:
            base = f.read().strip() or "0.0.0"
    except OSError:
        base = "0.0.0"
    try:
        import subprocess
        kw = dict(cwd=here, stderr=subprocess.DEVNULL, timeout=3)
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], **kw).decode().strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "-uno"], **kw).decode().strip()
        return f"{base}+{sha}{'-dirty' if dirty else ''}"
    except Exception:
        return base


APP_VERSION_BASE = ""
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION"),
              encoding="utf-8") as _vf:
        APP_VERSION_BASE = _vf.read().strip()
except OSError:
    pass
APP_VERSION = _load_app_version()

# ==========================================
# STANDALONE .EXE PACKAGING: BUNDLED-RESOURCE / OUTBOARD-FILE PATHS
# ==========================================
# True once PyInstaller's bootloader has taken over (both --onedir and
# --onefile builds set this). Plain `python main.py` leaves it unset.
IS_FROZEN = bool(getattr(sys, "frozen", False))

# Directory the .exe itself lives in -- NOT the same as the bundled
# resource dir under --onefile (that's a temp extraction folder, see
# resource_path() below). This is where an outboard, user-editable file
# like anthropic_key.txt is expected to sit, next to the .exe.
APP_ROOT_DIR = os.path.dirname(sys.executable) if IS_FROZEN else os.path.dirname(os.path.abspath(__file__))


def resource_path(*parts):
    """Resolves a path to a bundled asset (audio/, web/static/, etc.) that
    works identically in dev (`python main.py`), a --onedir build (assets
    sit next to the .exe), and a --onefile build (assets are unpacked to
    the temp dir named in sys._MEIPASS at runtime)."""
    base = getattr(sys, "_MEIPASS", APP_ROOT_DIR)
    return os.path.join(base, *parts)


# ==========================================
# OUTBOARD ANTHROPIC API KEY (anthropic_key.txt, packaged .exe deployments)
# ==========================================
# Standalone-.exe convention: the key lives in a plain-text file named
# anthropic_key.txt sitting next to the .exe (APP_ROOT_DIR), so it can be
# swapped/rotated without rebuilding. Dev runs (`python main.py`) fall back
# to the ANTHROPIC_API_KEY environment variable if that file isn't present,
# same as before this feature existed. A frozen build with no usable key
# from either source is treated as a hard misconfiguration -- halt cleanly
# with a clear popup/console alert rather than limping along with AI
# features silently disabled.
ANTHROPIC_KEY_FILE_PATH = os.path.join(APP_ROOT_DIR, "anthropic_key.txt")


def _load_anthropic_api_key():
    key = ""
    try:
        if os.path.exists(ANTHROPIC_KEY_FILE_PATH):
            with open(ANTHROPIC_KEY_FILE_PATH, "r", encoding="utf-8") as f:
                key = f.read().strip()
    except Exception:
        key = ""

    if not key:
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()

    if not key and IS_FROZEN:
        message = (
            "CRITICAL ERROR: 'anthropic_key.txt' not found in root directory. "
            "Please create this file with your API key."
        )
        print(message)
        try:
            import tkinter as tk
            from tkinter import messagebox
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("Game Show Orchestrator -- Startup Error", message)
            root.destroy()
        except Exception:
            pass
        sys.exit(1)

    return key


# ==========================================
# HARDWARE PORTS & CANVAS SETTINGS
# ==========================================
# No ENTTEC_PORT here anymore (2026-08-19) -- drivers/dmx_driver.py finds
# the Enttec DMX USB PRO by USB VID/PID instead of a fixed path, since
# which /dev/ttyUSBx or COMx it lands on isn't stable across boots. Also
# means this one line no longer needs to differ between the Windows dev
# machine (COM5) and the Pi (was /dev/ttyUSB0) -- one less thing to keep
# in sync by hand when deploying.
MIDI_PORT_NAME = "Python_PMC_Port"

# Exact window caption of the pygame canvas simulator (set via
# pygame.display.set_caption() in graphics/matrix_canvas.py). Also used by
# drivers/rekordbox_driver.py's Z-order validator (win32gui.FindWindow) to
# resolve the canvas HWND -- kept as a single constant so the two stay in
# sync if the caption is ever changed.
CANVAS_WINDOW_TITLE = "6-Panel Game Show Matrix Simulator"

# USB-UART bridge chip used on the ESP32 DevKit V1 boards/clones this rig
# uses (Silicon Labs CP2102) -- shared by drivers/led_bridge.py (matrix
# panel ESP32), drivers/wled_engine.py (marquee WLED ESP32), and
# drivers/accent_engine.py (outline WLED ESP32) since all three
# auto-discover their board by USB VID/PID rather than a fixed port path
# (same reasoning as MIDI_PORT_NAME's comment above). All three boards can
# enumerate with the same VID/PID, so the modules coordinate over
# drivers/serial_ports.py (see that module's docstring) instead of each
# independently grabbing "the first matching port" and racing/colliding.
#
# 2026-09-21 fix: this used to also include the USB relay board's CH340
# VID/PIDs (config.USB_RELAY_VID_PID, a completely different chip family)
# -- relay_engine.py has always matched against its own dedicated
# USB_RELAY_VID_PID constant, never this set, so including CH340 here
# never actually helped identify the relay board; it only let
# led_bridge.py/wled_engine.py/accent_engine.py mistake the relay's own
# port for a candidate ESP32, wasting a full connect+6s-heartbeat-timeout
# cycle on it every rescan and confirmed live as part of an endless
# matrix-panel reconnect loop after a cold boot shuffled port indices
# (drivers/led_bridge.py logging "No heartbeat from /dev/ttyUSBn" against
# what was actually the relay's port). CH340 boards on this rig now only
# ever need to match config.USB_RELAY_VID_PID.
ESP32_USB_SERIAL_VID_PIDS = {(0x10C4, 0xEA60)}

# ==========================================
# PHYSICAL PANEL LAYOUT
# ==========================================
# 6 independent 32x16 LED panels arranged as a 3-row x 2-column grid:
#   Row 1: Panel 1, Panel 2
#   Row 2: Panel 3, Panel 4
#   Row 3: Panel 5, Panel 6
# Panels 1+2 are still combined into one logical 64x16 surface for headline
# text (see TOP_COMBINED). Panel IDs match the physical button numbering
# used by the game-show console (Btn1..Btn6).
PANEL_W = 32
PANEL_H = 16
ROW_GAP = 4  # simulator-only visual seam between rows

ROW_WIDTH = PANEL_W * 2
ROW1_Y = 0
ROW2_Y = PANEL_H + ROW_GAP
ROW3_Y = 2 * (PANEL_H + ROW_GAP)

PANELS = {
    1: (0, ROW1_Y, PANEL_W, PANEL_H),
    2: (PANEL_W, ROW1_Y, PANEL_W, PANEL_H),
    3: (0, ROW2_Y, PANEL_W, PANEL_H),
    4: (PANEL_W, ROW2_Y, PANEL_W, PANEL_H),
    5: (0, ROW3_Y, PANEL_W, PANEL_H),
    6: (PANEL_W, ROW3_Y, PANEL_W, PANEL_H),
}

# Panels 1+2 treated as a single logical 64x16 surface for headline text.
TOP_COMBINED = (0, ROW1_Y, ROW_WIDTH, PANEL_H)

MATRIX_WIDTH = ROW_WIDTH
MATRIX_HEIGHT = ROW3_Y + PANEL_H
# Dev-machine simulator window scale. Knocked down to ~1/3 of the original
# 10px-per-LED size (still an integer so the LED grid stays crisp) so the
# virtual matrix window doesn't dominate the dev display.
PIXEL_SCALE = 3
GAP = 1
# 2026-10-08 CPU survey: skip drawing the desktop preview window (simulator +
# overlay panel) while no monitor is plugged into the Pi -- it was ~80% of the
# app's CPU drawing to nowhere. The LED panels are fed either way.
SIMULATOR_SKIP_WHEN_HEADLESS = True

# Pixel size of just the LED-matrix render region within the window --
# separate from WINDOW_W/H below (Feature Update: right-side overlay panel),
# since the window is now wider than the matrix render region alone. Every
# existing matrix-render call site (graphics/matrix_canvas.py) keeps using
# this, unchanged.
MATRIX_RENDER_WIDTH_PX = MATRIX_WIDTH * PIXEL_SCALE
MATRIX_RENDER_HEIGHT_PX = MATRIX_HEIGHT * PIXEL_SCALE

# ==========================================
# RIGHT-SIDE UI OVERLAY PANEL (Feature Update)
# ==========================================
# Diagnostic/control panel added to the right of the LED-matrix simulator
# window: session token usage + estimated $/hr cost, live CPU/RAM (psutil),
# Auto-DJ transition fine-tuning, playback controls (volume, next/prev
# track), a "Suppress AI Functions" checkbox, a "Test Westminster Clock"
# button, and a master "CLOSE APP" button. See graphics/overlay_panel.py.
#
# Window is fixed at 800x480 (2026-08-09) to match the physical 7" Pi
# touchscreen this now runs on -- the old "panel must fit within
# MATRIX_RENDER_HEIGHT_PX, never grow height" constraint from here is gone;
# it existed only because drivers/rekordbox_driver.py's OCR needed the
# always-on-top canvas window to not cover more of Rekordbox's window than
# its crop-ratio math expected. That driver (and OCR entirely) was retired
# 2026-08-07, so there's no longer anything behind this window whose
# position matters -- WINDOW_H can be whatever the touchscreen actually is.
WINDOW_W = 800
WINDOW_H = 480
OVERLAY_PANEL_WIDTH_PX = WINDOW_W - MATRIX_RENDER_WIDTH_PX

# Anthropic pricing (Claude Haiku 4.5, config.AI_CLEANUP_MODEL -- the only
# model this app ever calls) used to turn drivers/token_tracker.py's raw
# input/output counts into a live session cost estimate on the overlay
# panel. $ per million tokens.
HAIKU_INPUT_COST_PER_MTOK = 1.00
HAIKU_OUTPUT_COST_PER_MTOK = 5.00

# ==========================================
# SCROLLING / MARQUEE TEXT ENGINE
# ==========================================
# 20 = exactly 1px per panel frame at led_bridge's 20 frames/s (2026-10-08;
# was 15 = 0.75px/frame, which stalled every 4th frame -- visible hitches).
SCROLL_SPEED_PX_PER_SEC = 20.0
SCROLL_PAUSE_SECONDS = 1.0

# How long each "page" stays up on the DJ-mode top display before
# cycling to the next one.
TOP_CYCLE_TRACK_SECONDS = 7.0
TOP_CYCLE_FACTOID_SECONDS = 6.0

# Panels 1+2 are driven as one logical 64x16 surface dedicated to the
# artist/track headline -- they are never dealt an idle animation (only
# panels 3-6 are), so the pair always works together for maximum text width.
#
# Set this True to let the top pair ALSO cycle to a "did you know" factoid
# page every TOP_CYCLE_FACTOID_SECONDS. False keeps artist/track up
# permanently, which is what the live rig asked for -- flip it back to True
# if you'd rather have the factoid share the top display again.
TOP_SHOW_FACTOID_PAGE = False

# How long a volume adjustment holds panel 6's overlay before it
# rejoins the idle animation rotation.
VOLUME_OVERLAY_HOLD_SECONDS = 2.0

# How long panel 3's AI-pipeline status indicator (star burst on success,
# dancing cat on failure) holds after the status changes. Once it expires,
# panel 3 rejoins the random idle animation deal so all four bottom panels
# stay lively. The failure reason is also echoed loudly to the console, so
# nothing is lost when the indicator steps aside.
STATUS_PANEL_HOLD_SECONDS = 4.0

# TV-remote-style hold-to-repeat: holding the volume control fires one
# immediate step, waits INITIAL_DELAY, then keeps stepping every
# REPEAT_INTERVAL seconds until released.
VOLUME_HOLD_INITIAL_DELAY_SECONDS = 0.35
VOLUME_HOLD_REPEAT_INTERVAL_SECONDS = 0.10

# ==========================================
# AI TITLE CLEANUP (background OCR polish)
# ==========================================
# Set this in your environment before launching, e.g. (PowerShell):
#   $env:ANTHROPIC_API_KEY = "sk-ant-..."
# Never hardcode the key here directly. Packaged .exe builds instead read
# ANTHROPIC_KEY_FILE_PATH (anthropic_key.txt next to the .exe) -- see
# _load_anthropic_api_key() above.
ANTHROPIC_API_KEY = _load_anthropic_api_key()
# Runtime features (title cleanup, factoid/quiz generation) are cost-gated to
# Haiku -- this app never spends Sonnet-tier tokens on its own background
# calls. claude-3-5-haiku-20241022 was retired 2026-02-19; claude-haiku-4-5
# is its direct replacement.
AI_CLEANUP_MODEL = "claude-haiku-4-5"

# Master on/off switch. If False, the background AI cleanup worker never
# starts and everything falls back to the existing regex/XML sanitizer only.
AI_CLEANUP_ENABLED = bool(ANTHROPIC_API_KEY)

# Minimum seconds between AI cleanup requests, PER DECK. Prevents spamming
# the API during a fast-mixing set where OCR text is changing rapidly.
AI_CLEANUP_MIN_GAP_SECONDS = 4.0

# Hard timeout per API call so a slow/hung request can never back up the
# cleanup queue or bleed into the next track's cleanup attempt.
AI_CLEANUP_TIMEOUT_SECONDS = 2.5

# Where the on-disk cleanup cache lives (raw OCR string -> cleaned title/artist).
# Persists across runs so a track you've already cleaned up once doesn't cost
# another API call the next time it's cued up.
AI_CLEANUP_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_cleanup_cache.json")

# To force-clear the cache for testing, set this env var to match before
# launching, e.g. (PowerShell):
#   $env:CLEAR_AI_CACHE = "wipe-it"
# Change the string below to whatever secret you want.
AI_CLEANUP_CACHE_CLEAR_SECRET = "wipe-it"

# ==========================================
# AI TRACK FACTOIDS + QUIZ CONTENT
# ==========================================
# Reuses the same Anthropic API key/model as the title cleanup above -- both
# are pinned to AI_CLEANUP_MODEL (Haiku). Runtime question generation never
# spends Sonnet/Opus tokens.
FACTOID_AI_ENABLED = AI_CLEANUP_ENABLED
FACTOID_TIMEOUT_SECONDS = 6.0

# Negative-result cache TTLs, so a transient network hiccup can be
# retried later but an AI "I don't actually know this song" verdict
# doesn't get re-asked every time the track comes back up.
FACTOID_FAILURE_RETRY_SECONDS = 300        # network/timeout/parse errors
FACTOID_UNKNOWN_RETRY_SECONDS = 86400      # AI explicitly wasn't confident

# ==========================================
# TRACK QUESTION PRE-FETCH QUEUE (3-per-track background buffer)
# ==========================================
# As soon as a deck's track is confidently identified (no button press
# required), drivers/factoid_engine.py background-fetches quiz questions for
# it, one Haiku call at a time, until the local cache holds this many
# distinct questions. Once full, the cache is never re-queried for that
# track (replays cost nothing) until a question is consumed by gameplay.
TRACK_QUESTIONS_PER_TRACK = 3
TRACK_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "track_cache.json")

# ==========================================
# QUESTION AUDIT (web page /questions, drivers/question_audit.py)
# ==========================================
# Operator-started only (never runs on its own during a show), so unlike the
# runtime calls above these are allowed to spend Sonnet/Opus tokens: a wrong
# "correct answer" in front of a paying room is the one failure this business
# can't afford. The AI audit answers each question BLIND (without seeing the
# stored answer) and compares. "Deep verify" on a single question uses the
# bigger model.
QUESTION_AUDIT_MODEL = "claude-sonnet-5-5"
QUESTION_DEEP_AUDIT_MODEL = "claude-opus-5-5"
QUESTION_AUDIT_TIMEOUT_SECONDS = 90.0
QUESTION_AUDIT_WORKERS = 3                 # parallel audit calls in a bulk run
# Cost ESTIMATES for the audit page's "how much to audit" picker, US$ per
# million tokens (input, output). Check console.anthropic.com pricing and
# edit if they differ -- only the on-screen estimate uses these.
QUESTION_AUDIT_PRICE_PER_M = (3.0, 15.0)        # QUESTION_AUDIT_MODEL
QUESTION_DEEP_AUDIT_PRICE_PER_M = (15.0, 75.0)  # QUESTION_DEEP_AUDIT_MODEL
# Short (LED) version limits. The LED wording is a terse headline
# ("#1 toy in 1999?"), written from the full phone question; the prompt aims
# for QUESTION_SHORT_TARGET_CHARS, MAX is the hard ceiling.
QUESTION_SHORT_TARGET_CHARS = 32
QUESTION_SHORT_MAX_CHARS = 48
QUESTION_SHORT_CHOICE_MAX_CHARS = 24
# Long (phone) version limits.
QUESTION_LONG_MAX_CHARS = 280
QUESTION_LONG_CHOICE_MAX_CHARS = 80

# Priority tiers for TrackQuestionEngine's background worker queue (lower
# number = served first). A Hot Track import's prefetch (drivers/
# hot_track_engine.py) jumps ahead of the currently-playing deck's own
# per-frame refill requests in the shared queue.
FACTOID_HOT_TRACK_PREFETCH_PRIORITY = 0
FACTOID_NORMAL_PREFETCH_PRIORITY = 10

# ==========================================
# COLOR PALETTE
# ==========================================
RED_FULL = (255, 0, 0)
RED_DIM = (120, 0, 0)
RED_OFF = (20, 0, 0)
BLACK = (0, 0, 0)

# ==========================================
# QUIZ MODE: SELECT-THEN-GRADE FLOW
# ==========================================
# The physical LED matrix panels are red-only hardware -- unlike the DMX
# RGB par can (below), they cannot reproduce green/blue. All matrix-side
# quiz states (armed/winning/wrong/reveal) use RED_FULL/RED_DIM/BLACK
# only, distinguished by brightness and motion (pulsing/blinking)
# instead of hue.

# NOTE: Fixture 1 no longer changes color on answer-select (retired in favor
# of a strict win/pulsing-green -> loss/solid-red -> reset/black indicator
# lamp) -- "armed" feedback is now shown purely on the LED matrix panel via
# _draw_selected_panel(). See drivers/lighting_engine.py.

# Multi-question game loop: total seconds the scorecard (win/loss
# celebration + "SCORE: X/Y" page) holds after grading before either
# auto-advancing to the next pre-fetched question for the same track (if
# one is queued) or returning to DJ_MODE.
GAME_SCORECARD_HOLD_SECONDS = 5.0

# How long of that window is the win/loss celebration (matrix pulse + DMX)
# before it switches to the "SCORE: X/Y" stats page. The remainder of
# GAME_SCORECARD_HOLD_SECONDS is the stats page.
QUIZ_CELEBRATION_HOLD_SECONDS = 2.5
QUIZ_STATS_HOLD_SECONDS = GAME_SCORECARD_HOLD_SECONDS - QUIZ_CELEBRATION_HOLD_SECONDS

# True/False wrong-answer correction reveal gets its own, longer hold
# (2026-08-09 fix) -- it's scrolling marquee text (graphics/text_render.py),
# not a static flash, and at SCROLL_SPEED_PX_PER_SEC a realistic correction
# sentence takes several times longer than QUIZ_CELEBRATION_HOLD_SECONDS to
# complete even one scroll pass, so the old shared 2.5s was cutting it off
# before the room could read it. Only the correction reveal gets the longer
# hold -- the stats page afterward keeps its normal QUIZ_STATS_HOLD_SECONDS.
# 2026-09-18: this flat guess is superseded by graphics/text_render.py::
# scroll_pass_duration(), which times the hold to the actual correction
# text's real scroll-pass length (plus a 2s read buffer) instead -- kept
# here only as the function's own fallback default (see its call site in
# graphics/matrix_canvas.py::_render_quiz_mode()).
QUIZ_TF_CORRECTION_HOLD_SECONDS = 8.0

# Non-T/F wrong-answer hold (2026-09-18): long enough for the correct
# answer's flashing-text/marquee-blink reveal (one second on, one second
# off, repeating) to run its course before the game auto-advances to the
# next question. Only applies to a genuinely wrong single-player grade --
# a correct answer, a True/False correction (its own scroll-based hold
# above), and multiplayer results all use their own hold logic.
QUIZ_WRONG_ANSWER_HOLD_SECONDS = 5.0
# Reveal (2026-11-29): the correct answer's panel button (and its circle on the practice TV) flashes
# from the grade until the next question loads or the set ends -- never longer than this.
QUIZ_CORRECT_LED_FLASH_MAX_SECONDS = 30.0
# On the LAST question of a round (nothing queued to advance into) the
# post-grade hold is at least this long before returning to DJ mode, so people
# not playing on the app have time to read the right answer (2026-09-30).
QUIZ_LAST_ANSWER_HOLD_SECONDS = 5.0
# Teams on phones (2026-11-23 beta test): the "who got it right" result holds this long before the
# score page (QUIZ_STATS_HOLD_SECONDS) -- the old 2.5 s left only ~5 s between questions once every
# team had answered, too short for a room to react, talk and get a drink.
QUIZ_MULTI_RESULT_HOLD_SECONDS = 7.5
# Idle teams (2026-11-23): a team that misses this many questions in a row gets "Still playing?" on its
# phone; one more miss and it is idle -- off the leaderboards, LED rankings and solo-challenge team
# lists, and it no longer holds up "everyone has answered". Its score is kept; any tap brings it back.
IDLE_PROMPT_AFTER_MISSES = 3

# ==========================================
# GAMEPAD BUTTON DEBOUNCE (Btns 5-8)
# ==========================================
BUTTON_DEBOUNCE_SECONDS = 0.15

# Btn2 (normal-trivia gate, moved off Btn6 2026-08-12) plays audio on every
# accepted press and can launch an API call -- a wider guard than the other
# buttons so a single physical press can never stack duplicate fetches/
# sounds. Btn6 (now a dedicated, always-local Price Game trigger) reuses
# this same constant for its own debounce.
QUIZ_GATE_DEBOUNCE_SECONDS = 0.4

# Btn2 pulls instantly from the pre-fetched track_cache.json queue -- no
# network call happens at press time. This timeout only covers the
# cold-start case (brand new track, cache still filling, or no internet): if
# the queue is still empty this many seconds after the press, force a local
# fallback_questions.json question in and enter GAME_MODE anyway so the DJ is
# never left hanging.
QUIZ_GATE_EMPTY_CACHE_TIMEOUT_SECONDS = 10.0

# ==========================================
# DMX: 11-FIXTURE / 176-CHANNEL RIG
# ==========================================
# Fixture 1 (ch 1-16): GenericRGB Par, WIN/LOSS indicator lamp only.
# Fixtures 2-11 (16ch each): Rockville MINIRF4 V2 uplighting.
DMX_FIXTURE_CHANNELS = 16
DMX_NUM_FIXTURES = 11
DMX_TOTAL_CHANNELS = DMX_FIXTURE_CHANNELS * DMX_NUM_FIXTURES  # 176

# DMX adapter type (drivers/dmx_driver.py, 2026-11-18). "auto": an ENTTEC DMX USB PRO is spoken to in
# its own packet protocol (the rig); any other FTDI USB-RS485 DMX cable (e.g. the Letotech cable on the
# Lenovo, no onboard buffer) is driven raw as "Open DMX": the computer makes the break and timing.
# Force with "pro" or "open".
DMX_MODE = "auto"
DMX_OPEN_CHANNELS = 200                 # channels sent in open mode (covers fixtures + relay + head block)
DMX_OPEN_FPS = 30                       # refresh rate in open mode

# 3-channel DMX relay block, address 177 (right after the 176-channel
# fixture rig above -- see pi_deploy or the dip-switch note from setup).
# Relay logic per the hardware: any non-zero channel value energizes that
# relay, 0 de-energizes it. Relay 1 does a brief one-shot pulse on the
# BIG WIN game SFX (see inputs/gamepad.py::trigger_big_win() and
# drivers/dmx_driver.py::pulse_channel()/poll_pulses()) -- deliberately
# gated on state.sfx_enabled the same as the sound itself, so muting Game
# SFX also silences the relay.
RELAY1_CHANNEL = 177
RELAY2_CHANNEL = 178
RELAY3_CHANNEL = 179
RELAY_PULSE_SECONDS = 0.25

# ZU&RU 70W RGBW moving head, the show's robotic "face" (drivers/dmx_head.py).
# 14-channel mode at address 180 (right after the relay block): 1/2 pan
# coarse/fine, 3/4 tilt coarse/fine, 5 P/T speed (0 fast..255 slow), 6
# dimmer, 7 strobe, 8-11 R/G/B/W, 12 color macros, 13 auto/sound, 14 reset.
# Its color/brightness follow fixture 2 (an uplight), capped at
# DMX_HEAD_IDLE_BRIGHTNESS; on a graded answer it goes full green (nod) or
# red (shake) for DMX_HEAD_REACT_SECONDS, then fades back to the dim color.
DMX_HEAD_ENABLED = True
# Channel offsets (from DMX_HEAD_BASE_CHANNEL) of R, G, B, W. The manual says
# ch8-11 (offsets 7-10) but this unit lit one slot early (2026-09-29: sent
# green -> blue, red -> green), i.e. ch7-10 (offsets 6-9).
DMX_HEAD_RGBW_OFFSETS = (6, 7, 8, 9)
DMX_HEAD_BASE_CHANNEL = 180
DMX_HEAD_IDLE_BRIGHTNESS = 0.10
DMX_HEAD_MIN_BRIGHTNESS = 0.05   # floor -- never darker than this while the show runs
DMX_HEAD_SMOOTH_SECONDS = 0.5    # low-pass on idle brightness/color so beat flashes don't strobe it
# Positions are in coarse DMX units. Pan (replacement unit, measured
# 2026-10-05): 0-255 = one full turn, ~1.4 deg/unit, higher = clockwise;
# 0 and 255 alias (255->0 doesn't move). Straight ahead = pan 0 (the base
# can't be turned -- wiring), so the seam is right at front: every pan move
# goes one-sided to the right and back (dmx_head._swing), and crossing to
# the left only happens as a deliberate full spin (DMX_HEAD_SPIN_*).
# The old unit was ~1.06 deg/unit, so pan swings were scaled x0.75.
# Tilt ~0.53 deg/unit (6 = level, 176 = straight up), higher = up; tilt
# swings were doubled vs. the old unit to keep the same angles.
#
# 2026-10-28 -- "mannequin head" setup: a foam head rides on the lens of a
# second unit aimed straight UP (zenith), so pan turns the face and tilt tips
# it. That unit's menu pan range is 540 deg: 0-255 = 540 deg, ~2.12 deg/unit,
# so one full turn = DMX_HEAD_PAN_TURN_UNITS (85 units = 180, confirmed).
# Nose faces the audience at pan 170 (and 0, a full turn back); a spin turns
# 360 from 170 down to 0 and the next spin turns back -- never needs to unwind. Swings keep
# the old angles (x0.66 for the coarser pan); tilt motions are kept small so
# the head only tips slightly.
DMX_HEAD_PAN_CENTER = 170.0       # nose forward (photo-checked 2026-10-28; 42.5 = right cheek forward, 85 = nose to the back)
DMX_HEAD_PAN_TURN_UNITS = 170.0   # one 360 turn at the 540-deg pan setting
DMX_HEAD_TILT_CENTER = 199.0      # lens straight up on the mannequin unit (photo-checked 2026-10-28; 176/185/192 still leaned)
DMX_HEAD_SWAY_PAN_UNITS = 4.0     # ~8 deg each way
DMX_HEAD_SWAY_TILT_UNITS = 3.0    # ~1.5 deg -- subtle
DMX_HEAD_SWAY_BEATS = 4.0         # beats per full pan sway cycle (tilt is 2x as fast)
DMX_HEAD_SWAY_SPEED = 110         # P/T speed channel while swaying (smooth)
DMX_HEAD_SCAN_PERIOD_SECONDS = 9.0  # gameplay: one look-around every this many seconds
DMX_HEAD_SCAN_STOP_SECONDS = 1.1    # hold time at each side (blinks twice)
DMX_HEAD_SCAN_UNITS = 11.0          # sharp right/left look distance (~23 deg)
DMX_HEAD_REACT_SPEED = 0          # P/T speed channel during nod/shake (fast)
DMX_HEAD_REACT_SECONDS = 1.6      # full-color nod/shake duration
DMX_HEAD_FADE_SECONDS = 0.6       # fade back to the dim uplight color
DMX_HEAD_NOD_UNITS = 8.0          # tilt swing of a win nod (~4 deg -- subtle)
DMX_HEAD_SHAKE_UNITS = 11.0       # pan swing of a loss shake (~23 deg)
DMX_HEAD_REACT_CYCLES = 3
DMX_HEAD_SPIN_ENABLED = True      # full 360 spin on round start, winner, and right answers
DMX_HEAD_SPIN_SECONDS = 1.5       # duration of the spin ramp (3.0 was too slow)
DMX_HEAD_WIN_BLINK_HZ = 8.0       # right-answer green blink rate during the spin
DMX_HEAD_WIN_SOLID_SECONDS = 1.0  # solid green after the spin, before fading back
# True = the nod (win) moves the PAN axis and the shake (loss) moves TILT, for
# a mounting where the axes read the other way around (2026-09-29).
DMX_HEAD_SWAP_NOD_SHAKE_AXES = False

# ==========================================
# USB RELAY BOARD (4-channel, drivers/relay_engine.py, added 2026-09-14,
# corrected to 4 channels 2026-09-18)
# ==========================================
# Separate physical board from the 3-channel DMX relay block above -- a
# 4-channel USB relay module, addressed directly over its own serial link
# (NOT part of the 176-channel DMX universe). Protocol is the standard LCUS
# 4-byte command frame: [0xA0, channel(1-4), state, checksum], 9600 baud --
# see drivers/relay_engine.py's module docstring. Originally built assuming
# an 8-channel LCUS-8 board (hence the "point channel" living at 8) -- the
# real board only has 4 channels, channels 5-8 don't exist, corrected below.
#
# This board's CH340 USB-UART chip enumerates under the SAME VID/PID as
# some ESP32 clones already listed in ESP32_USB_SERIAL_VID_PIDS above.
# This board's firmware doesn't echo commands back (confirmed live
# 2026-09-14), so unlike led_bridge.py/wled_engine.py's heartbeat/JSON
# proof, relay_engine.py trusts VID/PID alone -- safe today since this is
# the only CH340 device on the rig (both ESP32 boards are CP2102). Would
# need a real disambiguation step if a CH340-based ESP32 (e.g. the
# still-pending accent board) ever joins. led_bridge.py/wled_engine.py's
# own port scans were fixed the same day this board was added
# (serial_ports.held_by(port) is None, not a hardcoded other-module name)
# so they can't fight over this board's port either way. Was undetected for
# a while (2026-09-18) because it was plugged into a dead port on the old
# USB hub -- moved to a new overcurrent-protected 4-port hub, enumerates
# fine now.
USB_RELAY_VID_PID = (0x1A86, 0x7523)
USB_RELAY_SERIAL_BAUD = 9600
USB_RELAY_CHANNEL_COUNT = 4
# Which channel gets the brief "point scored" pulse -- currently: Simon
# round cleared (drivers/simon_engine.py::press()'s round-clear block). NOT
# gated on state.sfx_enabled -- it's a physical scoring signal to external
# hardware, not an SFX accent.
#
# Channel 1 (2026-09-18: moved off channel 8, which doesn't exist on this
# 4-channel board) is meant to drive a physical electromagnetic doorbell --
# NOT wired up yet as of this correction, so this pulse only clicks the
# relay's own internal coil for now, nothing audible downstream. Once the
# doorbell is physically wired to channel 1, the same "one-shot relay timer
# in front of the coil caps the actual energized time" design intent from
# the original board still applies -- USB_RELAY_PULSE_SECONDS below only
# needs to reliably trigger that hardware timer, not be sized to the coil's
# safe duration; the software pulse is NOT what protects the coil.
USB_RELAY_POINT_CHANNEL = 1
USB_RELAY_PULSE_SECONDS = 0.25

# "BIG WIN" doorbell celebration (2026-09-18): inputs/gamepad.py::
# trigger_big_win() rings the doorbell USB_RELAY_BIG_WIN_RING_COUNT times
# in rapid succession (drivers/relay_engine.py::ring()) instead of playing
# the normal bigwin.wav SFX -- that play_processed_sound() call is
# commented out, not deleted, in case it's wanted again later.
# 120ms on/off cycle (2026-09-18 operator feedback: the original 250ms-on/
# 200ms-off felt too slow) -- 60ms each way, split evenly. Noticeably
# shorter than the single-ring USB_RELAY_PULSE_SECONDS (250ms) already
# proven to reliably trigger the one-shot hardware timer, so confirm by
# ear/feel that every one of the 8 strikes is actually landing at this
# speed, not just some of them -- tune the split (doesn't have to stay
# 50/50) if the solenoid can't fully reset between strikes this fast.
USB_RELAY_BIG_WIN_RING_COUNT = 4   # 2026-10-27 (was 8)
USB_RELAY_RING_ON_SECONDS = 0.05   # 2026-10-27: short hit so the cap isn't drained (was 0.06, 0.12)
USB_RELAY_RING_OFF_SECONDS = 0.18   # 2026-10-27: a bit more charge time (0.135 a touch short with the lower resistor; 0.5 = all solid at 50 ohm)

# Duck-call blower (2026-10-18, drivers/honk_engine.py): 12 V blower at 5 V on
# its own isolated supply, relay channel 4. Honks every time the whole room misses a question
# (2026-11-29; was every 2nd wrong in a row). Measured at 30 fps: spins up in ~0.1 s, full-pitch blast at
# ~0.33 s, honk dies ~0.77 s after power off -- so open with a long "dash" and
# keep every off gap short so the motor stays above the honk threshold.
HONK_ENABLED = True
HONK_RELAY_CHANNEL = 4
# Every honk is a fresh random dot/dash pattern (honk_engine._random_pattern),
# never the same rhythm twice in a row. All (min, max) seconds.
HONK_SPINUP_ON = (0.45, 0.70)    # the opening dash that gets the call sounding
HONK_DASH_ON = (0.26, 0.45)
HONK_DOT_ON = (0.08, 0.16)
HONK_DASH_SHARE = 0.35           # chance each later element is a dash
HONK_GAP_OFF = (0.08, 0.16)      # between elements
HONK_LETTER_GAP_OFF = (0.22, 0.32)  # an occasional longer pause (still under the ~0.77 s die-off)
HONK_LETTER_GAP_SHARE = 0.25
HONK_ELEMENTS = (2, 5)           # elements after the spin-up dash
HONK_MAX_ON_SECONDS = 1.0        # hard cap on any single ON, whatever the pattern says
HONK_MAX_TOTAL_SECONDS = 3.0     # hard cap on a whole pattern
# SUPER BLAST when Simon is lost on the real buttons: a long solid, then a
# random staccato tail. Motor runs 1.75 A steady (3.5 A at start) -- 3 s on is fine. Own caps.
# 2026-12-15 (operator): OFF -- the super blast hangs the HDMI extender boxes (the TV picture freezes);
# a lost Simon gets an ordinary honk. The ordinary honk's on-times are short enough not to.
HONK_SUPER_ENABLED = False
HONK_SUPER_SOLID_ON = (2.6, 3.0)
HONK_SUPER_ELEMENTS = (5, 8)
HONK_SUPER_MAX_ON_SECONDS = 3.0
HONK_SUPER_MAX_TOTAL_SECONDS = 6.0
# between honks (contact wear, stuck-button chatter) -- under the ~13 s two quick
# wrong answers can take, so the 4th/6th... still honk
HONK_COOLDOWN_SECONDS = 10.0

# Self-flashing green light (2026-10-27, drivers/green_light_engine.py) on USB
# relay channel 2: contact closed while a graded round's result is on screen,
# when every connected phone player got it right, or the panel/joystick pick
# was right. MAX_ON is only a safety cap.
GREEN_LIGHT_ENABLED = True
GREEN_LIGHT_RELAY_CHANNEL = 2
GREEN_LIGHT_MAX_ON_SECONDS = 40.0

# Red self-flashing vehicle strobe (2026-10-19, drivers/strobe_engine.py): 12 V,
# 175 mA, on USB relay channel 3. It flashes by itself whenever powered; the Pi
# only switches it on/off, in blocks (quick power cycles step these lights to
# their next flash pattern).
STROBE_ENABLED = True
STROBE_RELAY_CHANNEL = 3
STROBE_MIN_ON_SECONDS = 3.0
STROBE_MIN_OFF_SECONDS = 3.0
STROBE_MAX_ON_SECONDS = 30.0     # hard cap on one ON, whatever wants it
# Last seconds of a live question (2026-10-23): STROBE_COUNTDOWN_FLASHES short
# power pulses, each STROBE_COUNTDOWN_ON_SECONDS long with STROBE_COUNTDOWN_GAP_SECONDS
# dark between them, the last one ending STROBE_COUNTDOWN_END_SECONDS before
# time's up (3 x 0.5 s + 2 x 2 s + 0.5 s -> the first starts 6 s out). Each
# pulse plays siren.wav on the USB card (the "internal speaker"). These
# pulses skip the MIN_ON/MIN_OFF blocks below.
STROBE_COUNTDOWN_FLASHES = 3
STROBE_COUNTDOWN_ON_SECONDS = 0.5
STROBE_COUNTDOWN_GAP_SECONDS = 2.0
STROBE_COUNTDOWN_END_SECONDS = 0.5
STROBE_COUNTDOWN_SOUND = resource_path("audio", "sound_effects", "siren.wav")
STROBE_SIMON_LOST_SECONDS = 6.0  # with the honk's super blast
STROBE_NO_WINNERS_SECONDS = 4.0  # phone round, nobody right
STROBE_NET_ON_SECONDS = 4.0      # network red: this long ...
STROBE_NET_EVERY_SECONDS = 20.0  # ... out of every this long

# ==========================================
# MARQUEE LIGHTS (2026-08-23, drivers/wled_engine.py)
# ==========================================
# "Marquee lights" = the WS2811 "bullet bulb" LEDs outlining the edges of
# the physical panel sections -- distinct from the pixels *inside* the
# panels, which drivers/led_bridge.py's own ESP32 already drives. Driven by
# a separate ESP32 running third-party WLED firmware (not esp32_firmware/
# Display.ino). Now that this board lives permanently on the rig next to
# the Pi (2026-09) instead of moving between the dev laptop and the show
# rig, drivers/wled_engine.py prefers a direct USB-serial link (WLED's
# native Adalight/"LEDstream" realtime-input protocol) and falls back to
# DDP (a realtime UDP pixel-push protocol WLED also supports natively)
# over WiFi -- e.g. when working on this board from the dev laptop instead
# of the Pi. WLED_HOST/WLED_DDP_PORT below are about that DDP fallback
# specifically (still addressed by mDNS hostname rather than a raw IP for
# the same reason as this file's own ENTTEC_PORT, since the DDP path can
# still land on whatever network the board was last tested on); the
# serial link needs no address, just USB-VID/PID auto-discovery (see
# ESP32_USB_SERIAL_VID_PIDS above). MARQUEE_-prefixed constants below are
# about the lights themselves, independent of either transport.
#
# WLED_SERIAL_ENABLED = True (2026-09-02): was False while this board ran
# WLED's "esp32dev_debug" build (WLED_DEBUG's verbose Serial prints
# corrupted the Adalight stream -- see git history/this file's prior
# comment here for the full diagnosis). Board was reflashed with a
# standard (non-debug) WLED 0.15.2 release build via its own web OTA
# updater; confirmed via /json/info afterward -- release: "ESP32" (was
# "ESP32_DEBUG"). Re-enabling serial gets the marquee off WiFi/DDP
# entirely, which is the actual fix for the WiFi-jitter chase-pattern
# stutter DDP could never fully avoid -- not just another mitigation.
WLED_SERIAL_ENABLED = True
# Marquee heartbeat (drivers/wled_engine.py _heartbeat): the Pi asks WLED for
# its version once a second over the Adalight link. False = only log when the
# board stops answering; True = after 6s of silence close the port and
# re-enumerate its USB device (software unplug/replug), then reconnect --
# which also reboots the ESP32. Verified answering every second mid-stream
# 2026-10-03 before turning this on.
WLED_HEARTBEAT_RESET = True
#
# Hardware is a work in progress -- LED counts/segments below will grow as
# more panels get wired; confirm against the physical rig before trusting
# them stale. As of this note: LEDs 1-30 outline the combined "title"
# panels (1 and 2 together, 2x width hence 30 rather than 18), LEDs 31-102
# outline panels 3-6 individually at 18 LEDs each -- matching
# config.py's own PANELS dict for the matrix (6 physical panels; the
# marquee only has 5 outline sections because 1+2 combine into one "title"
# run). All 5 sections now wired. Pixel index 0 of EACH segment starts at
# that segment's top-right corner (confirmed against the physical build,
# direction of travel around the loop not yet confirmed -- verify
# empirically with a chase effect before relying on it).
WLED_HOST = "wled-2bb8e8.local"
WLED_DDP_PORT = 4048
# This board's factory MAC (lowercase, no colons, matching WLED's own
# JSON format -- same as config.ACCENT_WLED_MAC's format) -- derived
# from WLED_HOST's mDNS hostname and confirmed against `ip neigh`/lsusb
# output for this board's IP. Used by drivers/wled_engine.py to
# positively verify a candidate USB-serial port is actually this board
# before connecting (2026-09-15), rather than the old reject-based
# elimination, which only worked for exactly two indistinguishable
# candidates and broke once the accent board (also CP2102) existed --
# see drivers/wled_engine.py's _reconcile_with_led_bridge history.
MARQUEE_WLED_MAC = "b0a7322bb8e8"
MARQUEE_TOTAL_LEDS = 102
# "reverse": physical loop-travel direction isn't confirmed yet (only the
# top-right start corner is) -- flip per-segment here if a chase effect
# turns out to visually run backwards once seen live, rather than
# reworking the effect code itself.
MARQUEE_SEGMENTS = {
    "title": {"start": 0, "count": 30, "reverse": False},    # panels 1+2 combined outline
    # panel3/panel4 fixed 2026-09-14: the physical strip is snaked
    # title -> panel4 -> panel3 -> panel5 -> panel6, NOT in panel-number
    # order -- confirmed live (Simon's green/panel3 command was visually
    # landing on panel4's real outline while panel4's own command also
    # correctly landed there, i.e. panel3's declared range was physically
    # sitting on panel4's wiring). Every caller addresses segments by
    # name, so swapping just these two start offsets is the whole fix.
    "panel4": {"start": 30, "count": 18, "reverse": False},  # panel 4 outline -- wired right after title
    "panel3": {"start": 48, "count": 18, "reverse": False},  # panel 3 outline -- wired after panel4
    "panel5": {"start": 66, "count": 18, "reverse": False},  # panel 5 outline
    "panel6": {"start": 84, "count": 18, "reverse": False},  # panel 6 outline
}

# --- Third ESP32/WLED board: "outlines" accent strip (rebuilt 2026-09-15) ---
# A separate, third board from the marquee/outline ESP32 above
# (WLED_HOST/MARQUEE_* -- USB-serial + DDP, raw pixel push for
# frame-accurate chase effects). Drives a 120-lamp strip, controlled by
# WLED preset/effect switches only (no second WiFi client, no per-pixel
# timing needed for this effect).
#
# The originally-purchased board (a WeGoIOT "ESP32 WLED" DOM-WLE-18P
# commercial controller) was a dead end for wired control -- its
# exposed "IO33/GND" terminal turned out to be WLED's plain pushbutton
# input, not a UART, and its "INPUT/UART" USB-C jack never enumerated
# as a USB device at all despite ruling out cable/power/hub one at a
# time. Replaced with a blank ESP32 DevKit V1, flashed 2026-09-15 with
# stock WLED v16.0.1 via esptool (bootloader_esp32_8m.bin @0x1000 +
# partitions_c3_4m.bin @0x8000, both from install.wled.me/bin/boot/,
# app @0x10000 from the GitHub release -- confirmed booting and
# answering WLED's JSON API over serial before going into the rig).
#
# This replacement board enumerates on the same Silicon Labs CP2102
# chip as the matrix and marquee boards (VID/PID identical, even the
# same blank embedded serial number "0001") -- the "prefer a different
# chip" advice from the original purchase didn't pan out. Since
# drivers/serial_ports.py's heartbeat-elimination only ever handled
# TWO indistinguishable candidates (confirmed: it briefly caused a
# 5s main-loop stall bouncing between three when this board's USB
# first showed up unidentified, 2026-09-14 log), drivers/
# accent_engine.py instead identifies its own port positively by
# asking each unclaimed CP2102 candidate for its WLED info ({"v":true}
# over serial) and checking the "mac" field against ACCENT_WLED_MAC
# below -- burned into this specific chip at manufacture, so it can't
# collide with the matrix or marquee board no matter which USB port or
# enumeration order they land on.
ACCENT_WLED_MAC = "704bca4ef5cc"  # this board's factory MAC (from esptool chip_id / WLED's own /json/info), lowercase no colons to match WLED's own JSON format
ACCENT_SERIAL_BAUD = 115200
ACCENT_EFFECT_CYCLE_SECONDS = 3.0
# Built-in WLED effect IDs (not user-defined presets -- these ship with
# every WLED install, so the bring-up test below works with zero WLED
# configuration). Exact IDs/names can shift slightly between WLED
# versions; picked for visually obvious changes (solid/breathe/rainbow/
# chase/fireworks), not for the specific IDs mattering.
ACCENT_TEST_EFFECTS = [0, 2, 9, 38, 66]

# --- Accent strip effect selection (2026-09-15, replaced 2026-09-18) ---
# Used to be a 13-entry curated mapping onto the closest-looking WLED
# effect per DMX DJ_THEME_* pattern, aesthetically pairing the accent
# strip's motion with the DMX rig's bespoke Python animations. Replaced at
# the user's request with direct selection from WLED's FULL default effect
# catalog instead -- state.accent_theme_index is now literally a WLED
# effect ID (index into this list), not an index into a curated subset.
# The curated aesthetic-pairing idea may come back later as a way to trim
# this list down to a shorter "recommended" set (see git history for the
# original 13-entry mapping if that's revisited), but for now it's every
# effect WLED ships, per the user's explicit "let's go with what's default
# in WLED."
#
# Verified live 2026-09-18 against this board's own GET /json/eff (WLED
# 16.0.1, "Niji" build, fxcount 220) -- index-aligned with the board's own
# effect IDs, NOT guessed from generic WLED docs (this build's effect list
# includes the newer "PS " particle-system effects and doesn't necessarily
# match every WLED release 1:1). Re-verify against /json/eff if this
# board's firmware is ever upgraded, since IDs can shift between releases.
ACCENT_EFFECT_NAMES = [
    "Solid", "Blink", "Breathe", "Wipe", "Wipe Random", "Random Colors", "Sweep", "Dynamic",
    "Colorloop", "Rainbow", "Scan", "Scan Dual", "Fade", "Theater", "Theater Rainbow", "Running",
    "Saw", "Twinkle", "Dissolve", "Dissolve Rnd", "Sparkle", "Sparkle Dark", "Sparkle+", "Strobe",
    "Strobe Rainbow", "Strobe Mega", "Blink Rainbow", "Android", "Chase", "Chase Random",
    "Chase Rainbow", "Chase Flash", "Chase Flash Rnd", "Rainbow Runner", "Colorful",
    "Traffic Light", "Sweep Random", "Chase 2", "Aurora", "Stream", "Scanner", "Lighthouse",
    "Fireworks", "Rain", "Tetrix", "Fire Flicker", "Gradient", "Loading", "Rolling Balls",
    "Fairy", "Two Dots", "Fairytwinkle", "Running Dual", "Image", "Chase 3", "Tri Wipe",
    "Tri Fade", "Lightning", "ICU", "Multi Comet", "Scanner Dual", "Stream 2", "Oscillate",
    "Pride 2015", "Juggle", "Palette", "Fire 2012", "Colorwaves", "Bpm", "Fill Noise",
    "Noise 1", "Noise 2", "Noise 3", "Noise 4", "Colortwinkles", "Lake", "Meteor",
    "Copy Segment", "Railway", "Ripple", "Twinklefox", "Twinklecat", "Halloween Eyes",
    "Solid Pattern", "Solid Pattern Tri", "Spots", "Spots Fade", "Glitter", "Candle",
    "Fireworks Starburst", "Fireworks 1D", "Bouncing Balls", "Sinelon", "Sinelon Dual",
    "Sinelon Rainbow", "Popcorn", "Drip", "Plasma", "Percent", "Ripple Rainbow", "Heartbeat",
    "Pacifica", "Candle Multi", "Solid Glitter", "Sunrise", "Phased", "Twinkleup", "Noise Pal",
    "Sine", "Phased Noise", "Flow", "Chunchun", "Dancing Shadows", "Washing Machine",
    "Rotozoomer", "Blends", "TV Simulator", "Dynamic Smooth", "Spaceships", "Crazy Bees",
    "Ghost Rider", "Blobs", "Scrolling Text", "Drift Rose", "Distortion Waves", "Soap",
    "Octopus", "Waving Cell", "Pixels", "Pixelwave", "Juggles", "Matripix", "Gravimeter",
    "Plasmoid", "Puddles", "Midnoise", "Noisemeter", "Freqwave", "Freqmatrix", "GEQ",
    "Waterfall", "Freqpixels", "RSVD", "Noisefire", "Puddlepeak", "Noisemove", "Noise2D",
    "Perlin Move", "Ripple Peak", "Firenoise", "Squared Swirl", "PacMan", "DNA", "Matrix",
    "Metaballs", "Freqmap", "Gravcenter", "Gravcentric", "Gravfreq", "DJ Light", "Funky Plank",
    "Shimmer", "Pulser", "Blurz", "Drift", "Waverly", "Sun Radiation", "Colored Bursts",
    "Julia", "RSVD", "RSVD", "RSVD", "Game Of Life", "Tartan", "Polar Lights", "Swirl",
    "Lissajous", "Frizzles", "Plasma Ball", "Flow Stripe", "Hiphotic", "Sindots", "DNA Spiral",
    "Black Hole", "Wavesins", "Rocktaves", "Akemi", "PS Volcano", "PS Fire", "PS Fireworks",
    "PS Vortex", "PS Fuzzy Noise", "PS Ballpit", "PS Box", "PS Attractor", "PS Impact",
    "PS Waterfall", "PS Spray", "PS GEQ 2D", "PS GEQ Nova", "PS Ghost Rider", "PS Blobs",
    "PS DripDrop", "PS Pinball", "PS Dancing Shadows", "PS Fireworks 1D", "PS Sparkler",
    "PS Hourglass", "PS Spray 1D", "PS 1D Balance", "PS Chase", "PS Starburst", "PS GEQ 1D",
    "PS Fire 1D", "PS Sonic Stream", "PS Sonic Boom", "PS Springy", "PS Galaxy",
    "Color Clouds", "Slow Transition",
]
ACCENT_FX_PUDDLES = 134  # "Puddles" (WLED sound-reactive effect) -- the show open's outline look; index into ACCENT_EFFECT_NAMES
ACCENT_FX_SOLID = 0  # "Solid" -- used for the white/Price-Game look and flash() confirmations
ACCENT_FX_BREATHE = 2       # "Breathe" -- story songs (drivers/oz_story.py)
ACCENT_FX_CHASE = 28        # "Chase"
ACCENT_FX_CHASE_FLASH = 31  # "Chase Flash"

# Story songs (drivers/oz_story.py, graphics/oz_scene.py): the top panels, marquee and
# outline act out a story for one hand-picked song (Pink Floyd's On the Run as the Wizard
# of Oz tornado). False turns the whole thing off.
STORY_SONGS_ENABLED = True

# WLED's own built-in multi-color gradient palettes (2026-09-26), selectable
# per song as an alternative to a flat swatch from DJ_COLOR_PALETTE -- lets
# the outline strip show a real blended gradient (e.g. "Autumn": orange/
# yellow/brown) instead of one solid hue. state.accent_palette_index is a
# direct index into this list == WLED's own "pal" ID, same "no curated
# subset" convention as ACCENT_EFFECT_NAMES/state.accent_theme_index above.
#
# PLACEHOLDER -- NOT yet verified against this board's own GET /json/pal
# (the Pi was powered off when this was written). This is WLED's widely-
# documented stock palette ordering, but ACCENT_EFFECT_NAMES' own history
# is a direct warning not to trust that for THIS specific board/firmware
# ("Niji" build, 220 effects -- not a stock effect count either) without
# checking: IDs can shift between releases and a custom build may add or
# reorder entries. Re-verify (and correct this list) the next time the Pi/
# board is powered on, the same way ACCENT_EFFECT_NAMES was confirmed
# against /json/eff, before trusting index-based palette picks in the show.
ACCENT_PALETTE_NAMES = [
    "Default", "* Random Cycle", "* Color 1", "* Colors 1&2", "* Color Gradient", "* Colors Only",
    "Party", "Cloud", "Lava", "Ocean", "Forest", "Rainbow", "Rainbow Bands", "Sunset", "Rivendell",
    "Breeze", "Red & Blue", "Yellowout", "Analogous", "Splash", "Pastel", "Sunset 2", "Beach",
    "Vintage", "Departure", "Landscape", "Beech", "Sherbet", "Hult", "Hult 64", "Drywet", "Jul",
    "Grintage", "Rewhi", "Tertiary", "Fire", "Icefire", "Cyane", "Light Pink", "Autumn", "Magenta",
    "Magred", "Yelmag", "Yelblu", "Orange & Teal", "Tiamat", "April Night", "Orangery", "C9",
    "Sakura", "Aurora", "Atlantica", "C9 2", "C9 New", "Temperature", "Aurora 2", "Retro Clown",
    "Candy", "Toxy Reaf", "Fairy Reaf", "Semi Blue", "Pink Candy", "Red Reaf", "Aqua Flash",
    "Yelblu Hot", "Lite Light", "Red Flash", "Blink Red", "Red Shift", "Red Tide", "Candy2",
]

# The outline board's own saved WLED presets (2026-09-25), selectable per
# song as an alternative to the raw effect+color look above -- id -> display
# name. Hand-copied snapshot of the board's GET /presets.json, same
# maintenance model as ACCENT_EFFECT_NAMES: presets are built/renamed in
# WLED's own app (see state.accent_orchestrator_enabled's "disconnect"
# toggle), so re-sync this by hand (curl http://192.168.1.10/presets.json)
# whenever that happens -- IDs and names are NOT stable on their own, and a
# stale entry here just silently loads whatever now lives at that ID. The
# board's IP has moved before (was .6, confirmed .10 on 2026-09-25) --
# check current DHCP lease if this curl doesn't connect.
ACCENT_PRESETS = {
    1: "Vvv",
    2: "Yeh",
    3: "Ballll",
    4: "Fire1",
    5: "Fire 2",
    6: "GreenDefault",
    7: "Neon lust",
    8: "Dropper",
    9: "Dingy brown sides",
    10: "Volume",
    11: "Blue vu",
    12: "Megablinds",
    13: "Purple carpet",
    14: "Blinking edges",
}

# Presets built around WLED's own sound-reactive effects (re-synced from the
# board 2026-10-01, MAC-verified): each is one full-strip mirrored segment
# with its own palette, speed and sliders already dialed in on the board.
# The engine applies these as-is -- no state.accent_speed override (it would
# flatten the tuned per-preset speed) -- and they win over the generic
# accent_sound_enabled "bare GEQ" fallback, which sends no colors/palette
# and so renders with whatever the previous look left behind.
ACCENT_AUDIOREACTIVE_PRESETS = {8, 9, 10, 11, 12, 13, 14}


def _load_accent_presets_snapshot():
    """accent_presets.json (written by the admin panel's "Audit outline board
    -> Sync presets") overrides the hand-copied dicts above, in place, so the
    maintenance step above no longer has to be done by hand."""
    import json as _json
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "accent_presets.json"),
                  "r", encoding="utf-8") as f:
            d = _json.load(f)
        ACCENT_PRESETS.clear()
        ACCENT_PRESETS.update({int(k): str(v) for k, v in d.get("presets", {}).items()})
        ACCENT_AUDIOREACTIVE_PRESETS.clear()
        ACCENT_AUDIOREACTIVE_PRESETS.update(int(i) for i in d.get("audioreactive", []))
    except Exception:
        pass


_load_accent_presets_snapshot()

# Preset id -> WLED segment IDs whose primary color gets replaced when the
# operator picks an override color for that preset (drivers/accent_engine.py
# ::_send_preset()). Presets not listed have no override and the UI hides
# the color picker for them. Fire1/Fire 2's segments 1-3 share the orange
# flame color; segment 0 is left black on purpose (natural heat palette).
ACCENT_PRESET_OVERRIDE_TARGETS = {4: [1, 2, 3], 5: [1, 2, 3]}

# WLED loads a "ps" preset asynchronously and ignores anything else in the
# same request, so a segment color override has to follow as its own
# request once the preset has actually landed -- this is that gap.
ACCENT_PRESET_OVERRIDE_DELAY_SECONDS = 0.3

# Leaving a multi-segment preset (Fire1/Fire 2/Neon lust) for a raw look
# collapses the strip back to one full-length segment first -- otherwise the
# raw look's plain {"seg": {...}} only reaches one segment and the rest keep
# running the preset. Segment 0's stop is deliberately oversized (WLED clamps
# it to the real strip length, which is NOT ACCENT_TOTAL_LEDS below -- the
# presets themselves run segments out past LED 420), and IDs 1..this-1 are
# deleted via stop=0 (a no-op for IDs that don't exist).
ACCENT_SEGMENT_RESET_MAX_ID = 16
ACCENT_SEGMENT_RESET_STOP = 9999

# Periodic full-resend interval (2026-09-26) -- drivers/accent_engine.py::
# sync_to_show_state() forces a complete resend of the current look/
# brightness on this cadence regardless of whether anything looks changed,
# to self-heal a WLED-side reset that never drops the USB-serial
# connection: this board's CP2102 bridge chip is separate silicon from the
# ESP32 running WLED, so a firmware-only crash/reboot on the ESP32 (which
# reloads WLED's own saved boot preset, confirmed live as preset 6/
# GreenDefault) can leave the serial port nominally still open the whole
# time -- no write ever fails, so _try_find_and_claim()'s own reconnect-
# triggered reset (added 2026-09-25 for the *detectable* disconnect case)
# never fires. Confirmed as the real remaining cause of a second "stuck on
# green, board never recovers" report the same day, after the reconnect
# fix alone didn't hold. This bounds how long the board can silently drift
# from the show's intended look to at most this many seconds, without
# needing to actually detect the reset. Trades a periodic (harmless but
# visible) effect restart for that guarantee -- kept long enough that the
# restart isn't distracting under normal operation.
ACCENT_REASSERT_INTERVAL_SECONDS = 30.0

# Approximate RGB stand-ins for DJ_COLOR_PALETTE's three dedicated-emitter
# looks (white lamp/amber lamp/uv) -- those store r=g=b=0 with the real
# intensity on a separate white/amber/uv attribute (see the DJColor class
# above), which only makes sense for the DMX fixtures' actual White/Amber/
# UV emitters. The accent strip is plain RGB, so sending those colors
# as-is would mean literal black -- these substitute the closest visible
# color instead. UV in particular can only ever be approximated this way;
# RGB LEDs cannot produce real ultraviolet light.
ACCENT_DEDICATED_EMITTER_RGB = {
    "white lamp": (255, 255, 255),
    "amber lamp": (255, 140, 0),
    "uv":         (120, 0, 255),
}

# WLED's built-in "Theater Chase" effect -- the "movie marquee" bulb-chase
# look from drivers/wled_engine.py's _apply_simon() top-strip pattern
# (every SIMON_MARQUEE_CHASE_SPACING'th pixel lit, shifting over time),
# now offered as a selectable accent-strip option too, per user request
# 2026-09-15 ("I like that effect, I want it to be part of the theme
# rotation"). Plain (13) uses whatever color is currently set, matching
# the Simon pattern's actual look; Rainbow (14) cycles hue instead --
# kept as a named alternative in case that variant is ever wanted.
ACCENT_FX_THEATER = 13
ACCENT_FX_THEATER_RAINBOW = 14

# WLED's built-in rainbow-cycle effect, used for accent_sound_enabled's
# sibling gradient control (state.accent_gradient_mode == "rainbow") --
# accent is effect-driven, not raw-pixel like the marquee, so "rainbow"
# here means selecting this built-in effect rather than hand-computing
# per-pixel hues. Same ID already referenced as the 3rd entry of
# ACCENT_TEST_EFFECTS's bring-up cycle; named separately here since that
# list is a test-cycle order, not meant as a lookup table for this.
ACCENT_FX_RAINBOW = 9

# Follow-up-question grading feedback on the outline strip (2026-09-20
# request): the plain white "non-DJ" look (ACCENT_FX_SOLID above) holds
# through the question itself, but a panel-button grade now briefly
# overrides it with a distinct right/wrong cue -- "Blink" (col[0] only) for
# a wrong answer, flat "Solid" green (see ACCENT_QUIZ_CELEBRATION_* below)
# for a right one.
ACCENT_FX_BLINK = 1

# Outline strip's OWN grading-hold windows (2026-09-27 request: "linger
# longer with the next question"), deliberately decoupled from
# QUIZ_CELEBRATION_HOLD_SECONDS/QUIZ_WRONG_ANSWER_HOLD_SECONDS above --
# those gate the marquee/matrix and are capped by GAME_SCORECARD_HOLD_
# SECONDS, since drivers/factoid_engine.py::_apply_active_question() resets
# state.quiz_locked/quiz_graded_at the instant the next question loads. The
# outline strip is meant to keep bathing the room in the grade color well
# past that point, so drivers/accent_engine.py tracks its own captured
# grading timestamp instead of state.quiz_locked staying true.
ACCENT_QUIZ_CELEBRATION_HOLD_SECONDS = 6.0
# How much of that window is flat solid green before the crossfade to white
# below kicks in. A "Sparkle+" twinkle (col[0] base + white sparkle dots)
# was tried here first and confirmed live 2026-09-27 to read as bad static,
# not a nice twinkle -- solid green is deliberately plain instead.
ACCENT_QUIZ_CELEBRATION_SOLID_SECONDS = 4.0
# WLED's own per-request "tt" crossfade duration (tenths of a second) for
# the one-shot green-to-white dissolve once ACCENT_QUIZ_CELEBRATION_SOLID_
# SECONDS elapses -- overrides the board's default transition time for
# just this one command, so every other look change stays an instant cut.
ACCENT_QUIZ_CELEBRATION_DISSOLVE_TT_DS = 20
ACCENT_QUIZ_WRONG_HOLD_SECONDS = 8.0

# Song-change / medley-hook transition styles on the outline board
# (drivers/accent_engine.py TRANSITION_STYLES, WLED 16 "bs" blending styles).
# Times are WLED tenths of a second.
ACCENT_TRANSITION_FILE = "outline_transition.json"  # {"song": style, "medley": style} -- the remote's pickers
ACCENT_FX_FAVORITES_FILE = "outline_fx_favorites.json"  # [effect ids] starred on the remote's outline Effect picker
ACCENT_SONG_TRANSITION_DEFAULT = "dissolve"
ACCENT_MEDLEY_TRANSITION_DEFAULT = "wipe_fwd"
ACCENT_DEFAULT_TRANSITION_DS = 7     # the board's own 0.7s fade, restored after each styled change
ACCENT_STYLED_TRANSITION_DS = 8      # wipe/push/etc. between normal songs
ACCENT_MEDLEY_TRANSITION_DS = 5      # snappier for ~15s medley hooks
ACCENT_FLASH_WHITE_S = 0.12          # "Flash white": full-bright white hold before the next look
ACCENT_FLASH_FADE_DS = 4             # ...then fade from white into it
ACCENT_STYLED_WINDOW_S = 6.0         # only the first look change this soon after a new track is styled
ACCENT_PREVIEW_HOLD_S = 2.5          # remote Preview: time on white before transitioning back

# Total LED count on the accent strip. Confirmed live 2026-09-25 against
# this board's own GET /json/info ("leds":{"count":423,...}, MAC-matched to
# config.ACCENT_WLED_MAC to be sure it's this board) -- NOT the "120 lamp
# strip" figure this used to hold, which was the user's own spec, never
# cross-checked against the board (it wasn't reachable over WiFi at the
# time). Re-verify via /json/info if the strip is ever rebuilt.
# Segment geometry for the engine's own (raw, non-preset) looks, copied from the board's
# "Megablinds" preset (2026-10-01): one full-strip segment, MIRRORED, with the effect
# offset to 152 so the visual runs out from the middle and reads as the display split in
# half. (The operator said 151; Megablinds -- the stated reference -- has 152. Change here.)
ACCENT_SEGMENT_OFFSET = 152
ACCENT_SEGMENT_MIRROR = True
ACCENT_SEGMENT_REVERSE = False
ACCENT_TOTAL_LEDS = 423

# Segment split for the "top panel only" vs "all panels" movie-chase
# variants -- GUESS pending confirmation of the accent strip's actual
# physical wiring layout (unlike the marquee, whose MARQUEE_SEGMENTS were
# measured against the real build). Defaulting to the same 30-LED "title"
# span the marquee uses for its own top-panel section, purely because
# it's the only known reference point on this rig -- confirm/adjust
# against the real strip's physical layout before trusting this.
ACCENT_TOP_SEGMENT_LED_COUNT = 30

# Marquee light-show timing (drivers/wled_engine.py::update()). v1 scope is
# deliberately a simplified subset of the DMX rig's full state machine
# (drivers/lighting_engine.py) -- show-phase gating, DJ-color sync, a game-
# mode chase, win/loss flashes, and Westminster twinkle, but NOT yet the
# mystery-sting/song-intro-sparkle branches DMX also handles. Reuses the
# DMX rig's intro timing (SHOW_INTRO_* further down this file).
MARQUEE_FLASH_SECONDS = 0.25
MARQUEE_DJ_BREATHE_PERIOD_SECONDS = 4.0

# DJ-mode "dance" patterns, selected by state.marquee_theme_index (its own
# independent index since the 2026-09-17 per-fixture-type decoupling --
# see DJ_FEATURE_ORDER/MARQUEE_THEME_NAMES above). See drivers/
# wled_engine.py's _DJ_PATTERNS list.
MARQUEE_DJ_WAVE_LENGTH_LEDS = 12     # traveling brightness wave's wavelength, in pixels
MARQUEE_DJ_WAVE_SPEED_SECONDS = 3.0  # seconds for the wave to shift one full wavelength
MARQUEE_DJ_CHASE_LAP_SECONDS = 2.0   # (unused since 2026-10-05: Complement Chase is now a full-loop gradient at MARQUEE_DJ_RAINBOW_SPEED)
MARQUEE_DJ_BOUNCE_PERIOD_SECONDS = 3.0  # seconds per full there-and-back sweep, bounce pattern
MARQUEE_TWINKLE_SOFT_SPARK_RATE = 0.02  # "Twinkle Soft": chance per LED per 40 fps frame of a new sparkle
MARQUEE_TWINKLE_SOFT_DECAY = 0.94       # glow kept per frame (~0.3 s half-life at 100% speed)
MARQUEE_DJ_BOUNCE_GRADIENT_PERIOD_SECONDS = 8.0  # "Bounce Continuous": out-and-back sweep of the gradient
# Bounce pivots (2026-10-05): per segment, the position (0-based within the
# segment, wiring order) of the CENTER of one horizontal edge. Bounce Comet /
# Bounce Continuous mirror around it, so they turn around at that center and
# at the opposite edge's center instead of at the wiring seam (a corner).
# GUESS until checked with the admin "Show bounce centers" button (green =
# this pivot, blue = the opposite center, red = the segment's first LED).
MARQUEE_SEGMENT_CENTERS = {"title": 8, "panel4": 15, "panel3": 11, "panel5": 14, "panel6": 2}
# title: 6 was 2 bulbs off center; 4 was confirmed the WRONG way by the user
# (2026-10-05) -> 8. Panels: from the overlay photo (MARQUEE_LAYOUT below),
# each the top edge's center bulb (old guess 3 sat on a side).

# Physical bulb map (2026-10-05, read off a photo of the "Show bounce
# centers" overlay; units = photo pixels, x right, y DOWN). Per segment, the
# straight runs in wiring order: (x0, y0, x1, y1, count) -- `count` bulbs
# evenly spaced from (x0,y0) to (x1,y1) inclusive. Every loop is 3 bulbs
# per side; title 12 along top/bottom, panels 6. Used by the marquee
# track-change transitions (wled_engine._bulb_xy) for wipes/shapes.
MARQUEE_LAYOUT = {
    "title":  [(1250, 712, 1260, 537, 3), (1195, 470, 275, 452, 12),
               (230, 518, 225, 658, 3), (290, 725, 1190, 745, 12)],
    "panel4": [(1225, 808, 1225, 808, 1), (1285, 865, 1280, 1018, 3),
               (1215, 1070, 815, 1062, 6), (770, 1005, 770, 875, 3),
               (830, 800, 1170, 805, 5)],
    "panel3": [(650, 1060, 240, 1068, 6), (190, 995, 190, 835, 3),
               (270, 797, 665, 800, 6), (712, 880, 712, 1045, 3)],
    "panel5": [(712, 1150, 707, 1305, 3), (655, 1385, 225, 1385, 6),
               (195, 1335, 195, 1160, 3), (255, 1115, 685, 1120, 6)],
    "panel6": [(790, 1115, 1225, 1132, 6), (1275, 1195, 1275, 1360, 3),
               (1185, 1390, 815, 1385, 6), (765, 1310, 765, 1180, 3)],
}

# Track-change transition (every song change, manual Next or Auto-DJ), in
# step with the matrix board wipe: a WHITE band sweeps left -> right
# clearing the old look to dark (while the matrix slides its old content
# off), the board holds dark through the crossfade/VO, then a band in the
# new song's marquee color sweeps left -> right revealing the new look at
# the same moment the matrix wipes its new content in (TRANSITION_REVEAL_SECONDS).
MARQUEE_TRANSITION_ENABLED = True
MARQUEE_TRANSITION_SECONDS = 0.6   # clear-to-dark sweep (= matrix slide-out)
TRANSITION_REVEAL_SECONDS = 0.6    # reveal sweep, marquee AND matrix together
# Shapes (drivers/transition_shapes.py):
#   "wipe_lr"      -- left -> right
#   "center_out"   -- a box growing from the board's center out to the edges
#   "edges_in"     -- the reverse: closing in from the frame to the center
#   "curtain"      -- top -> bottom
#   "diagonal"     -- top-left corner -> bottom-right corner
#   "flash"        -- whole board pops white / the new color, then fades
#   "sparkle_wipe" -- left -> right with a trail of white sparkles behind
#   "pixel"        -- random-order pixel dissolve (matrix in 4x4 blocks)
# Plain crossfades (no sweeper) take these in turn:
TRANSITION_STYLES = ["wipe_lr", "center_out", "edges_in", "curtain",
                     "diagonal", "flash", "sparkle_wipe", "pixel"]
# Sweeper-paired styles (2026-10-06): a song change that plays a sweeper
# takes its style from the sweeper's file-name class (the name minus its
# trailing number, longest prefix wins), rotating within the class's list.
# Classes measured from the files: hb = short punchy hits, st/Superfriends =
# sparkly star sounds, sweep = bright fast whooshes, sweeper = mid sweeps.
SWEEPER_TRANSITION_STYLES = {
    "hb": ["flash"],
    "st": ["sparkle_wipe"],
    "superfriends": ["sparkle_wipe"],
    "sweep": ["wipe_lr", "diagonal", "curtain"],
    "sweeper": ["center_out", "edges_in", "pixel"],
}
TRANSITION_SPARKLE_TRAIL = 0.35   # sparkle_wipe: trail length behind the band (board widths)
TRANSITION_PIXEL_BLOCK = 4        # pixel dissolve: matrix block size in pixels
MARQUEE_TRANSITION_BAND = 0.12   # half-width of the bright band, as a fraction of board width
MARQUEE_LOCATE_SECONDS = 20.0
MARQUEE_DJ_RAINBOW_SPEED = 0.15      # hue cycles/sec, rainbow chase pattern
# Admin-panel DJ-dance dials (2026-10-05), saved per song as exceptions only
# (every track starts from these): brightness %, speed % (scales the
# patterns' clock; twinkle/confetti per-frame rates too), depth % = contrast
# of Twinkle Base / Confetti (50 = the original look; higher = darker
# background, crisper sparks), off = marquee dark for that song.
MARQUEE_DIAL_DEFAULTS = {"marquee_brightness": 100, "marquee_speed": 100, "marquee_depth": 50, "marquee_off": 0}
MARQUEE_SPEED_RANGE = (25, 300)
# DMX uplight pattern speed (2026-10-08): the pattern loop runs at the song's
# tempo divided by one of these -- 1 = full (current tempo), 2 = half, 4 =
# quarter. Saved per song as an exception only; every track starts at 1.
DMX_SPEED_DIVISORS = (1, 2, 4)

# Game-mode: an all-white comet-style chase per segment (loops within its
# own segment, not across the whole strip -- title and panel3 are two
# separate physical loops, not one continuous run) plus a periodic double
# flash burst. Deliberately keyed off state.price_game_active rather than
# only state.mode == MODE_GAME in drivers/wled_engine.py::update() -- Price
# Game sets price_game_active True immediately (drivers/price_game_engine.
# py::_arm_intro()) but doesn't flip state.mode to MODE_GAME until its
# ~3.5s strobe+banner intro finishes, so gating on mode alone left the
# marquee still doing the DJ pattern for that whole window instead of
# snapping to the chase the instant the round starts.
MARQUEE_GAME_CHASE_STEP_SECONDS = 0.06  # time per 1-pixel step of the comet
MARQUEE_GAME_COMET_LENGTH = 6           # lit pixels in the comet's fading tail
MARQUEE_GAME_FLASH_INTERVAL_SECONDS = 4.0  # how often a flash burst interrupts the chase
MARQUEE_GAME_FLASH_BURST_SECONDS = 0.15    # each of the burst's 2 flashes

# Tap-tempo: rolling window of taps used to compute the period, and the
# sane clamp range so a mis-tap can't produce a silly-fast/slow oscillation.
TEMPO_TAP_WINDOW = 4
TEMPO_PERIOD_MIN_SECONDS = 0.25
TEMPO_PERIOD_MAX_SECONDS = 2.0
TEMPO_PERIOD_DEFAULT_SECONDS = 0.6

# Per-track DMX lightshow memory (drivers/light_prefs_engine.py): whenever
# the operator manually adjusts tap-tempo/color/pattern in DJ mode, the
# resulting tempo period + color index + theme index are saved for the
# current track once LIGHT_PREFS_SAVE_DEBOUNCE_SECONDS pass with no further
# adjustment (so a burst of taps/cycles writes to disk once, not on every
# single press) -- retrieved automatically the next time that track's
# identified, so the operator's tuned look for a song survives past a
# single play. CSV, hand-editable like announcement_text.csv.
LIGHT_PREFS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "light_prefs")
LIGHT_PREFS_CACHE_PATH = os.path.join(LIGHT_PREFS_DIR, "light_prefs.csv")
LIGHT_PREFS_SAVE_DEBOUNCE_SECONDS = 2.5
# Append-only, timestamped log of every field change (see light_prefs_engine._log_changes).
LIGHT_PREFS_LOG_PATH = os.path.join(LIGHT_PREFS_DIR, "light_prefs_log.csv")
# Like songs look alike (drivers/look_matcher.py, 2026-10-07): a song with no
# hand-made look borrows the whole look of the most similar song the operator
# did design (genre/decade/energy/slow-dance/BPM/artist); one of the TOP_N
# closest, fixed per song. Nothing is saved for the borrowing song.
LOOK_BORROW_ENABLED = True
LOOK_BORROW_TOP_N = 3

# ==========================================
# SHOW CURATION: PER-TRACK METADATA (2026-08-12)
# ==========================================
# drivers/music_metadata_engine.py -- content/mood tags + descriptive
# attributes used to build audience-appropriate event profiles (Corporate,
# Wedding, Bar Night, Kids Birthday, Ladies Night, ...) that filter
# drivers/deck_orchestrator.py's next-track candidate pool. CSV,
# hand-editable like light_prefs.csv/announcement_text.csv.
#
# Two field families, deliberately modeled differently:
#   - Boolean content tags (explicit/slow_dance/never_charted) -- exclusion
#     filters ("no explicit lyrics at the corporate gig").
#   - Descriptive attributes (decade/genre/energy_rank) -- typed values for
#     browsing/sorting, and finer profile constraints later
#     ("energy_rank >= 3", "genre == Children's").
MUSIC_METADATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "music_metadata")
MUSIC_METADATA_PATH = os.path.join(MUSIC_METADATA_DIR, "music_metadata.csv")

# Fixed, short list -- free-text genre would be useless for filtering. Kept
# to 8 by design (2026-08-12 planning conversation): Rock absorbs
# alternative/indie rather than getting its own slot.
MUSIC_GENRES = [
    "Rock", "Adult Top 40", "Hip-Hop/Rap", "R&B/Soul",
    "Country", "Dance/Electronic", "Oldies/Classic", "Children's",
]
# Setup page decade checkboxes (2026-10-05), newest first; values match
# music_metadata_engine's "decade" tag ("1990s"), labels are what's shown.
MUSIC_DECADES = ["2020s", "2010s", "2000s", "1990s", "1980s", "1970s", "1960s", "1950s"]
MUSIC_DECADE_LABELS = {"1980s": "80s", "1970s": "70s", "1960s": "60s", "1950s": "50s"}

MUSIC_ENERGY_RANK_MIN = 1
MUSIC_ENERGY_RANK_MAX = 5

# How many tracks go into a single Haiku call for the Tag Library pass --
# large enough that a 479-track library only takes ~25 requests, small
# enough that one malformed/truncated response only costs a re-tag of that
# one batch, not the whole run.
MUSIC_TAG_BATCH_SIZE = 20

# Tempo-tap visual feedback: red flash outline on panels 3-6 decays to 0
# over this long from the moment Btn5 is held.
TEMPO_FLASH_DECAY_SECONDS = 0.1

# ==========================================
# SPACE INVADERS MINI-GAME (DJ-mode dual-button Easter egg)
# ==========================================
# Entered from DJ_MODE by holding/pressing Gamepad Button 1 AND Button 3
# simultaneously (pygame JOYBUTTONDOWN indices 0 and 2); exited immediately
# via Select or Start (indices 9/10 on this controller -- see
# SI_EXIT_BUTTONS below for the full index story). See inputs/gamepad.py
# for the entry/exit + movement/fire input handling,
# drivers/space_invaders_engine.py for the game loop, and
# graphics/matrix_canvas.py::_render_space_invaders for rendering.
#
# The play field spans the FULL matrix canvas (MATRIX_WIDTH x
# MATRIX_HEIGHT, 64x56 under the 3-row x 2-panel grid) rather than being
# confined to a single 32x16 panel -- a proper full-canvas arcade screen
# reads far better on the rig than a game crammed into one panel's worth
# of pixels. The invader grid below is sized for this narrower-but-taller
# canvas (was 128x36 under the old 2-row/4-wide layout).
SI_ENTRY_BUTTONS = (0, 2)   # pygame JOYBUTTONDOWN indices for physical Btn1 + Btn3
# Index history (2026-08-14), all confirmed live via the console's
# "[BUTTON] Raw Button Pressed" log on the Pi -- this controller's raw
# JOYBUTTONDOWN indices don't match the Windows/XInput ones the rest of
# this file's comments were originally written against:
#   - Windows: Select=6, Start=7 (matches the old "Btn7"/"Btn8" numbering).
#   - First Pi attempt used (6, 7) unchanged -- wrong on two counts: those
#     raw indices actually land on the SHOULDER buttons here, not
#     Select/Start, AND (separately) initial testing miscounted which
#     shoulder was which.
#   - Confirmed correct mapping: Select=9, Start=10. Both were previously
#     unhandled entirely (nothing in inputs/gamepad.py checked btn==9 or
#     btn==10), which is why they read as fully "dead" rather than merely
#     wrong -- this controller has more physical buttons than the
#     Windows pad did, pushing indices further out.
SI_EXIT_BUTTONS = (9, 10)   # pygame indices for physical Select, Start
SI_ENTRY_SOUND_VOLUME = 1.0

SI_INVADER_COLS = 4
SI_INVADER_ROWS = 4
SI_INVADER_SPACING_X = 12
SI_INVADER_SPACING_Y = 10
SI_INVADER_TOP_Y = 2
SI_INVADER_SIZE = 5                    # px, square sprite footprint
SI_INVADER_STEP_X = 2                  # px per formation step
SI_INVADER_DROP_Y = 3                  # px dropped when the formation hits an edge
SI_INVADER_TICK_START_SECONDS = 0.6    # step interval, full formation alive
SI_INVADER_TICK_MIN_SECONDS = 0.15     # step interval, last invader standing

SI_PLAYER_WIDTH = 5
SI_PLAYER_HEIGHT = 3
SI_PLAYER_Y_FROM_BOTTOM = 3            # px up from the bottom edge

# --- Milton Bradley "Simon" mini-game (2026-08-20) ---
# Second DJ-mode secret combo, same "in the same vein" pattern as
# SI_ENTRY_BUTTONS above. Originally (3, 4) -- changed to (0, 1) 2026-08-21,
# too awkward a reach on the physical pad. Only matters as the DEFAULT now
# that combos can be rebound in place from Joy Assign (see
# joystick_bindings.py's update_combo()) without touching this file again.
SIMON_ENTRY_BUTTONS = (0, 1)
SIMON_FLASH_ON_SECONDS = 0.45     # a pad lit/sounding, playback step or input echo
SIMON_FLASH_GAP_SECONDS = 0.25    # dark pause between playback steps
# Beat-locked playback (drivers/simon_engine.py): the first note of every
# playback comes in on the "one" of a bar of the running song (beat grid from
# medley_analysis.json) and steps stay on that grid. This nudges the landing
# time later (+) / earlier (-) to line up with what's HEARD -- the music's
# output buffer lags the song-position clock while the aux-card tone spawns
# quickly. Tune by ear.
SIMON_BEAT_OFFSET_SECONDS = 0.20
# Songs whose auto-detected bar "one" (which of the 4 beats) is wrong, keyed
# by music file name -> beat index 0-3 within the grid. "Hits from the Bong"
# was landing 2 beats late (detected 3, true 1) -- 2026-10-15.
# Trippy lit pad (graphics/simon_trip.py on the 1-bit LED panels,
# drivers/wled_engine.py::_apply_simon on the marquee bulbs): effect level
# climbs from round 1 (plain) to full on this round.
SIMON_TRIP_ROUNDS_TO_MAX = 10
# Deep-round surprise: past this many rounds, a lit pad sometimes flashes a
# small word or symbol INSIDE the square (where the player is looking), in
# sTraNgE cAsE. Chance is per lit step (playback or echoed press).
SIMON_WORD_AFTER_ROUND = 5
SIMON_WORD_CHANCE = 0.3
SIMON_WORD_MAX_WIDTH_PX = 28   # pad is 32px wide
SIMON_WORD_ADJECTIVES = ['*', '!?', '?!', '%%', ':)', '#', '&', '%', 'fuzzy', 'swirly', 'hazy', 'funky', 'dizzy', 'kooky', 'wavy', 'lucid', 'liquid', 'wild', 'neon', 'acid', 'high', 'deep', 'wow', 'zen', 'bold', 'oooh', 'far', 'lit', 'wet', 'pop', '!!!', '???', '(*)', ':O']
SIMON_TRIP_STRAIGHT_ROUNDS = 2   # rounds 1..N play plain; the effect starts the round after
SIMON_DOWNBEAT_OVERRIDES = {"10 Hits from the Bong.mp3": 1}
SIMON_FAIL_HOLD_SECONDS = 1.5     # correct-answer flash hold before the game ends/restarts
SIMON_SOUND_VOLUME = 0.9

# Physical Simon hardware (2026-09-11): real arcade buttons + LEDs wired
# directly to the Pi's 40-pin GPIO header, separate from the joystick-pad
# simulation above -- see drivers/simon_hardware.py for the bring-up/test
# driver these back (Advanced panel, web remote). BCM numbering (matches
# RPi.GPIO.setmode(GPIO.BCM)); physical pin numbers noted per operator's
# wiring notes.
SIMON_HW_BUTTON_PINS = {
    "green": 17,   # physical pin 11
    # 2026-10-22: panel rewired; the 2026-09-13 red/blue wedge below is commented out
    # so the pins follow the natural wiring again (red=27/pin 13, blue=23/pin 16).
    # "red": 23,   # physical pin 16 -- swapped with blue 2026-09-13, red/blue leads were crossed on the header
    "red": 27,     # physical pin 13
    "yellow": 22,  # physical pin 15
    # "blue": 27,  # physical pin 13 -- swapped with red 2026-09-13, red/blue leads were crossed on the header
    "blue": 23,    # physical pin 16
}  # common return: GND, physical pin 14
SIMON_HW_LED_PINS = {
    "green": 13,   # physical pin 33 -- 2026-09-13 remap (was wired one color off in a 4-way rotation): green/red/yellow/blue each mapped to the next color's old pin
    "red": 12,     # physical pin 32 -- 2026-10-22 red/blue LED outputs swapped (was red 5/pin 29)
    "yellow": 6,   # physical pin 31
    "blue": 5,     # physical pin 29 -- 2026-10-22 red/blue LED outputs swapped (was blue 12/pin 32)
}  # common return: GND, physical pin 30 -- LEDs run on 12V through a MOSFET per channel, GPIO only drives the gate
SIMON_HW_LED_PULSE_SECONDS = 1.0

# Panel-button LEDs outside Simon/trivia (drivers/panel_led_engine.py, 2026-10-09):
# a pressed button stays lit this long after release, and during ordinary
# music play the four LEDs run beat-synced patterns, switching pattern every
# PANEL_LED_PATTERN_BEATS beats (16 = 4 bars). The beat is the tap tempo the
# DMX uplights use, floored at PANEL_LED_MIN_BEAT_SECONDS so a mis-tap can't
# make them strobe.
PANEL_LED_PRESS_LINGER_SECONDS = 0.25
PANEL_LED_PATTERN_BEATS = 16
PANEL_LED_MIN_BEAT_SECONDS = 0.25

# Real-game entry via the physical arcade buttons (2026-09-13), separate
# from the joystick's secret-combo Easter egg above -- see drivers/
# simon_engine.py's "intro" phase / enter_simon_hardware(). Pad index 0-3
# order, matching both SIMON_HW_BUTTON_PINS/SIMON_HW_LED_PINS' dict order
# and panels 3-6 (graphics/matrix_canvas.py's _SIMON_PANEL_IDS) --
# explicit rather than reading dict key order so re-sorting either pin
# dict for documentation reasons can never silently reassign a pad index.
SIMON_HW_COLOR_ORDER = ["green", "red", "yellow", "blue"]
SIMON_HW_COLOR_RGB = {
    "green": (0, 255, 0),
    "red": (255, 0, 0),
    # Pure (255,255,0) reproduces as green on this marquee's LEDs (2026-09-14
    # operator feedback) -- red-shifted toward amber instead, reusing the
    # exact warm-amber value drivers/wled_engine.py::_resolve_marquee_color()
    # already uses as this same hardware's approximation for the DMX rig's
    # dedicated amber emitter (a color the operator confirmed looks good live).
    "yellow": (255, 140, 20),
    "blue": (0, 0, 255),
}
# Scales a color's brightness when shown as a static/steady/selection block
# (as opposed to mid-chase-animation, where colors already read fine since
# they're not a solid block). Yellow specifically still reads too bright as
# a steady color even after the amber shift above (2026-09-18 operator
# feedback) -- default 1.0 (unscaled) for any color not listed here.
SIMON_HW_COLOR_RGB_STEADY_SCALE = {
    "yellow": 0.5,
}
# "It's Simon!" intro jingle -- plays once while the top-panel banner/white
# chase and the panel3-6/physical-LED green-red-yellow-blue rotation run;
# the real game starts the instant it finishes. Not tracked in git (see
# pi_deploy/README.md's audio note) -- transferred to the Pi directly.
SIMON_INTRO_SOUND_PATH = resource_path("audio", "gameMusic", "simon.wav")
# DMX uplights during the Simon intro (2026-12-14): the lit pad's colour, changing on the beat only
# (drivers/lighting_engine.py::_render_simon_intro_dmx). (r, g, b, amber) -- yellow leans on the amber
# emitter like the marquee's yellow does. Several pads lit at once spread across the fixtures.
SIMON_DMX_COLORS = {
    "green": (0, 255, 0, 0),
    "red": (255, 0, 0, 0),
    "yellow": (255, 150, 0, 120),
    "blue": (0, 0, 255, 0),
}
SIMON_INTRO_FALLBACK_SECONDS = 3.0   # used only if the intro sound fails to load/play
SIMON_INTRO_MAX_SECONDS = 36.0       # hard cap so a stuck/looping sound can never hang the intro forever (2026-12-14: the new simon.wav runs 32.8 s)
# Loss sequence: the correct answer's LED (physical button + matrix panel
# accent + marquee panel color) flashes at this rate for SIMON_FAIL_HOLD_
# SECONDS while its own color's sound effect plays once.
SIMON_LOSS_FLASH_PERIOD_SECONDS = 0.11   # 110ms
SIMON_LOSS_FLASH_DUTY = 0.90             # 90% on, 10% off
# No button pressed for this long while waiting on the player ("input"
# phase) -> time out and return to DJ mode (2026-09-13, still experimental/
# tunable -- see drivers/simon_engine.py's _handle_input_timeout()).
SIMON_INPUT_TIMEOUT_SECONDS = 20.0
# Pause between the player finishing a round (their last correct press) and
# the computer replaying the full (now one-longer) sequence for the next
# round -- 2026-09-14, operator feedback that the old ~0.7s gap (just
# SIMON_FLASH_ON/GAP_SECONDS) felt unfairly abrupt.
SIMON_ROUND_BREAK_SECONDS = 2.0
# DJ deck duck for the duration of a Simon game (entry through end), same
# "fade to silent, fade back" shape as Price Game's background-music duck
# (drivers/price_game_engine.py) -- reuses that module's already-per-frame-
# pumped drivers/midi_driver.py::update_fader_tween().
SIMON_MUSIC_DUCK_TWEEN_SECONDS = 0.4
SIMON_MUSIC_RESTORE_TWEEN_SECONDS = 0.6
# Top-strip ("title" segment) marquee chase during Simon (drivers/
# wled_engine.py::_apply_simon) -- a theater-marquee bulb chase (every
# SIMON_MARQUEE_CHASE_SPACING'th pixel lit across the WHOLE loop at once,
# shifting by one pixel every SIMON_MARQUEE_CHASE_STEP_SECONDS) rather than
# a single moving comet, per 2026-09-14 operator feedback.
SIMON_MARQUEE_CHASE_SPACING = 4          # 1 lit pixel then 3 dark, repeating
SIMON_MARQUEE_CHASE_STEP_SECONDS = 0.09  # time per 1-pixel shift of the whole pattern
# "Get Ready" pause between the intro jingle ending and round 1's first
# tone (2026-09-14, operator feedback that the game started right on the
# song's last beat, too abruptly) -- top banner reads "GET READY", marquee
# chase keeps running, no pad lit; see drivers/simon_engine.py's
# _update_get_ready().
SIMON_GET_READY_SECONDS = 1.0  # was 2.0 -- 2026-09-14 operator feedback that the break felt a little long
# Extended hold on the final score display after a hardware loss (2026-09-
# 14, operator feedback the old flash-then-immediately-gone felt too quick
# to actually read the score) -- marquee chase resumes around the still-
# displayed round count for this long before the game actually ends. Only
# applies to hardware-sourced games; the joystick combo's auto-restart is
# unchanged. See drivers/simon_engine.py's _update_score_review().
SIMON_SCORE_REVIEW_SECONDS = 3.0

SI_PLAYER_SPEED = 60.0                 # px/sec while held

SI_BULLET_SPEED = 90.0                 # px/sec, travels upward
SI_FIRE_COOLDOWN_SECONDS = 0.25
SI_EXPLOSION_HOLD_SECONDS = 0.2

# Physical panel-seam gap compensation (2026-08-14): panels 3+4 and 5+6
# (rows 2/3) sit with a small real mounting gap between the left/right
# panel, unlike panels 1+2 (row 1), which are flush -- confirmed from a
# photo of the physical rig. Since this game draws straight across all six
# panels as one continuous field, a sprite crossing that seam on rows 2/3
# visually "splits": content lands correctly up to the seam, then the
# panel on the far side is physically farther away than the pixel data
# assumes, so its content reads as having jumped too far right. Rendering
# swallows this many logical columns right at the seam (rows 2/3 only,
# nothing is ever drawn there) and shifts everything to its right back by
# the same amount to close the gap -- the same "bezel compensation" trick
# used for wallpapers spanning a physical gap between two monitors.
# Tune by eye once live: 0 disables compensation entirely.
SI_ROW23_GAP_PX = 2

# Amplified game feedback: the instant an answer is graded, ALL 10 uplight
# fixtures (2-11) snap to a brief solid green/red pulse alongside Fixture 1's
# own win/loss lamp, then fall back to the normal game chase -- see
# inputs/gamepad.py::trigger_big_win/trigger_loss and
# drivers/lighting_engine.py::_render_grade_flash.
DMX_GRADE_FLASH_SECONDS = 0.25

# DJ-mode uplighting: 13 themes (drivers/lighting_engine.py::
# _dj_theme_frame) -- 12 beat-synced animations plus theme 12, "Solid" (a
# steady non-animating wash in the current color, for when the operator
# wants the pattern out of the way). Btn8 cycles through these 13 only --
# deliberately NOT including DJ_THEME_ALL_OFF_INDEX below, since landing on
# a dark stop while cycling through patterns live reads as an error, not a
# lighting choice. ALL LIGHTS OFF is still reachable as a deliberate direct
# selection (the admin panel's theme slider, /api/dmx/scene), just never
# something you can cycle into by accident.
DJ_THEME_COUNT = 13
DJ_THEME_ALL_OFF_INDEX = DJ_THEME_COUNT  # index 13 == all lights off (direct-select only)

# DJ-mode main theme color palette, cycled by Btn7.
#
# Every fixture (all 11 are Rockville MINIRF4 V2 as of 2026-08-11) carries
# dedicated White, Amber and UV emitters alongside RGB, so the last three
# looks below drive those single channels instead of mixing RGB. That's
# deeper and more saturated than an RGB approximation -- and for UV it's the
# only way to get real blacklight at all, since RGB "purple" emits no UV.
class DJColor(tuple):
    """One selectable uplight look. Subclasses tuple of (r, g, b) so any
    code that just unpacks `r, g, b = color` keeps working unchanged, while
    the white/amber/uv emitters ride along as attributes."""

    def __new__(cls, name, r=0, g=0, b=0, white=0, amber=0, uv=0):
        self = super().__new__(cls, (r, g, b))
        self.name = name
        self.white = white
        self.amber = amber
        self.uv = uv
        return self


DJ_COLOR_PALETTE = [
    DJColor("red",     r=255, g=0,   b=0),
    DJColor("amber",   r=255, g=120, b=0),
    DJColor("yellow",  r=255, g=255, b=0),
    DJColor("green",   r=0,   g=255, b=60),
    DJColor("cyan",    r=0,   g=180, b=255),
    DJColor("purple",  r=160, g=0,   b=255),
    DJColor("magenta", r=255, g=0,   b=160),
    # Dedicated-emitter looks (appended, never inserted -- saved per-track
    # prefs in light_prefs/light_prefs.csv store a bare color_index, so
    # reordering this list would silently repaint every remembered track).
    DJColor("white lamp", white=255),
    DJColor("amber lamp", amber=255),
    DJColor("uv",         uv=255),
    # Plain RGB blue/white (2026-09-27 request -- neither existed before:
    # "cyan"/"purple" are the closest blue-ish swatches, and "white lamp"
    # above is a DMX dedicated-channel look, not a usable RGB white for the
    # marquee/outline strip, which are plain RGB and would just render it
    # as black). Appended at the end, same index-stability reasoning as the
    # emitter block above.
    DJColor("blue",  r=0,   g=0,   b=255),
    DJColor("white", r=255, g=255, b=255),
]

# --- Per-fixture-type DJ look decoupling (2026-09-17) ---
# DMX, marquee, and outline/accent used to share one color_index/theme_index
# pair (whatever Btn7/Btn8 set applied to all three identically). Now each
# picks independently -- state.dmx_*/marquee_*/accent_* -- and Btn9 (new,
# see inputs/gamepad.py::handle_feature_select) selects which one Btn7/Btn8
# currently target.
DJ_FEATURE_ORDER = ("dmx", "marquee", "outline")
# Mirrors DMX_GRADE_FLASH_SECONDS/MARQUEE_FLASH_SECONDS's role, just for the
# new Btn9 "you just selected this feature" confirmation flash.
DJ_FEATURE_FLASH_SECONDS = 0.25

# Gradient is a control separate from the solid-color swatch picker (not
# extra DJ_COLOR_PALETTE entries) -- "adjacent"/"complementary" reuse
# drivers/color_utils.py::hue_shift() against whatever solid color is also
# selected; "rainbow" ignores the selected color entirely on every surface.
GRADIENT_MODES = ("off", "rainbow", "adjacent", "complementary")

# Human-readable names for the admin panel's DMX-pattern dropdown, index-
# aligned with drivers/lighting_engine.py::_dj_theme_frame's theme==N
# branches (0-12; index 13, DJ_THEME_ALL_OFF_INDEX, is deliberately not a
# cycle entry -- see that constant's own comment -- so it's not named here
# either, the admin panel offers it as a separate explicit action).
DJ_THEME_NAMES = [
    "Unison Breathe", "Chase Sweep", "Alternate", "Sparkle",
    "Converging Chase", "Twinkle Strobe", "Wave Gradient", "Heartbeat",
    "Bounce", "Comet", "Beat Flash", "Paired Chase", "Solid",
]

# Same idea for the marquee's admin-panel dropdown, index-aligned with
# drivers/wled_engine.py::_DJ_PATTERNS.
MARQUEE_THEME_NAMES = [
    "Breathe", "Wave", "Twinkle Base", "Call & Response",
    "Complement Chase", "Rainbow Chase", "Bounce Comet", "Confetti",
    "Movie Chase", "Bounce Continuous", "Twinkle Soft",
]

# WLED built-in effect ID for the outline/accent board's "sound" checkbox
# (state.accent_sound_enabled) -- confirmed live 2026-09-17 against this
# board's own /json/eff (WLED 16.0.1, fxcount 220, AudioReactive usermod
# compiled in per that session's work getting analog mic input configured).
# GEQ is the classic bar-graph audio-reactive look; other audio-reactive IDs
# on this same board/build if a different one is ever wanted: 137 Freqwave,
# 138 Freqmatrix, 141 Freqpixels, 155 Freqmap, 158 Gravfreq, 198 PS GEQ 2D.
# Re-verify against /json/eff if this board's WLED version ever changes --
# same caveat ACCENT_EFFECT_NAMES's own header comment already carries.
# 2026-10-03: switched from 139 GEQ, which WLED's own effect metadata marks
# matrix-only (2D) -- the outline is a single 1D strip. Gravcenter is a
# volume-reactive 1D VU meter from the centre out (drivers/wled_fx_meta.py
# lists every strip-capable sound effect; the remote's "Sound" filter too).
ACCENT_AUDIOREACTIVE_FX_ID = 156  # "Gravcenter"

# Game-mode chase pace (seconds per step across fixtures 2-11).
CHASE_PACE_MID_SECONDS = 0.12
CHASE_PACE_FAST_SECONDS = 0.05
CHASE_PACE_SLOW_SECONDS = 0.28

# Song-transition uplighting sequence (drivers/lighting_engine.py::
# trigger_song_transition(), called by drivers/deck_orchestrator.py the
# instant a track transition fires; see _song_intro_state() for the full
# phase machine), four stages, same for every track whether it has a saved
# look or not (2026-08-12 -- an earlier version treated recorded/unrecorded
# tracks differently, which wasn't intentional, just an artifact of how the
# sequence evolved):
#   1. WHITE FLASH  -- an instant, brief full-white pop (DMX_SONG_INTRO_
#      FLASH_SECONDS), a hard cut on and off, not a fade -- the "hey, look
#      up" beat.
#   2. BLACK        -- a hard cut to black. Held for at least
#      DMX_SONG_INTRO_BLACK_SECONDS (enough to cover a plain crossfade),
#      but on an ANNOUNCED transition it holds for however long the
#      station VO actually runs (2026-08-12): the room stays dark for the
#      whole announcement and the twinkles come up as it ends, rather than
#      the lights popping back on over the top of the voice-over.
#      drivers/deck_orchestrator.py passes the measured VO length into
#      lighting_engine.trigger_song_transition().
#   3. SPARKLE      -- the animated Sparkle pattern (drivers/
#      lighting_engine.py::_dj_theme_frame theme 3), forced to white
#      regardless of the track's actual color, held for
#      DMX_SPARKLE_INTRO_SECONDS -- the actual attention-grabbing loop.
#      Fades UP over DMX_SPARKLE_FADE_IN_SECONDS rather than hard-cutting,
#      so it emerges out of the blackout instead of snapping on. Runs at a
#      fixed DMX_SPARKLE_BPM regardless of the track's own tempo -- the
#      twinkle is a house cue with its own pulse, not a preview of the
#      song; the track's real tempo takes over at SETTLE.
#   4. SETTLE       -- fades UP (DMX_SONG_TRANSITION_FADE_IN_SECONDS) into
#      the track's real resolved look: its saved pattern/color if it has
#      one, otherwise one implied by its energy (see ENERGY_COLOR_NAMES/
#      ENERGY_THEME_INDICES below), resolved earlier in the sequence so
#      it's ready the instant this fade begins. This is also where the
#      stored/AI-predicted tempo resumes driving the pattern.
DMX_SONG_INTRO_FLASH_SECONDS = 0.15
# Game Mode question lighting (2026-12-11, replaces the white chase/flashes):
# once per new question a percussive hit -- every uplight full white, decaying
# to a steady DMX_QUESTION_WHITE_LEVEL white so the question is easy to read --
# held DMX_QUESTION_WHITE_HOLD_SECONDS, then a slow fade into the song's own
# color, solid (no chase, no flashes) at the same level, held until the next
# question (lighting_engine._render_game_uplights).
DMX_QUESTION_HIT_DECAY_SECONDS = 0.6     # full white -> steady white
DMX_QUESTION_WHITE_LEVEL = 0.70          # steady white / theme level (0-1)
DMX_QUESTION_WHITE_HOLD_SECONDS = 8.0    # reading time in steady white
DMX_QUESTION_TO_THEME_SECONDS = 8.0      # slow white -> song color fade
DMX_SONG_INTRO_BLACK_SECONDS = 1.0
DMX_SPARKLE_INTRO_SECONDS = 0.0    # 2026-12-18 operator: no white twinkle loop on a new song -- one flash, a dip to black, then fade into the look (was 15.0)
DMX_SPARKLE_FADE_IN_SECONDS = 1.0
DMX_SPARKLE_BPM = 130.0
DMX_SPARKLE_PERIOD_SECONDS = 60.0 / DMX_SPARKLE_BPM  # ~0.4615s
DMX_SONG_TRANSITION_FADE_IN_SECONDS = 2.5   # the fade from the black dip into the song's pattern (was 1.5)

# Mystery Band lighting sting (drivers/lighting_engine.py::
# trigger_mystery_blackout/release_mystery_blackout): every fixture snaps to
# full white, fades to black, and HOLDS there -- for however long the
# announcement VO runs -- until the "Who is this?" teaser actually appears,
# at which point the running pattern fades back in. The hold is open-ended
# by design (no timeout constant): its length is whatever the deferred
# teaser needs, so the room sits in darkness right up to the reveal.
DMX_MYSTERY_FLASH_SECONDS = 0.14
DMX_MYSTERY_FADE_OUT_SECONDS = 0.7
DMX_MYSTERY_FADE_IN_SECONDS = 1.2

# Per-track tempo fallback. Used when a track has no operator-saved tempo,
# no ID3 BPM tag, and the online (AI) BPM lookup either hasn't answered yet
# or came back unknown -- 120 BPM is a neutral dance-floor default that
# reads as deliberate rather than as whatever the previous track left
# behind. See drivers/deck_orchestrator.py and drivers/factoid_engine.py.
TEMPO_DEFAULT_BPM = 120.0
TEMPO_DEFAULT_PERIOD_SECONDS = 60.0 / TEMPO_DEFAULT_BPM  # 0.5s
# Sanity bounds for an AI-reported BPM before it's trusted/cached.
TEMPO_AI_BPM_MIN = 40.0
TEMPO_AI_BPM_MAX = 220.0

# Per-track energy classification (2026-08-12): "slow" | "fast" | "dark",
# fetched from the AI alongside bpm/release_year (drivers/factoid_engine.py,
# same request -- no extra API call) and cached per track key (drivers/
# light_prefs_engine.py's "energy" column). Reviewed the ~90 tracks the
# operator had already hand-picked colors/patterns for before adding this:
# those choices read as eclectic per-song taste rather than a consistent
# energy-coded system (e.g. "Thunderstruck" got red, a "slow" color below,
# despite being a driving anthem), so this taxonomy is built fresh from the
# palette given here rather than reverse-engineered from that CSV. A few
# choices do land right where you'd expect if you already think this way
# -- both AC/DC tracks got green (this file's "fast" color), and Pink
# Floyd's "Time" got UV (this file's "dark" color) -- which is reassuring
# but not enough of a pattern across ~90 songs to derive rules from safely.
#
# ENERGY_THEME_INDICES has no operator-specified mapping to work from (only
# colors were) -- it's my own judgment call grouping drivers/
# lighting_engine.py::_dj_theme_frame's patterns by how "urgent" their
# motion reads (steady/single-pulse vs. multi-point chase vs. sparse
# flicker), independent of pattern *speed*, which already tracks the
# track's actual tempo via state.dj_tempo_period regardless of this
# grouping. Straightforward to retune if it doesn't match what you
# picture -- these are just index lists.
ENERGY_COLOR_NAMES = {
    "slow": ["amber", "amber lamp", "uv", "purple", "red", "magenta"],
    "fast": ["white lamp", "green", "cyan"],
    "dark": ["purple", "uv", "cyan"],
}
ENERGY_THEME_INDICES = {
    "slow": [0, 6, 7, 10, 12],   # breathing, wave, heartbeat, beat-flash, solid
    "fast": [1, 4, 8, 9, 11],    # chase, bidirectional chase, bounce, comet, paired chase
    "dark": [2, 5, 6, 12],       # alternating, random twinkle, wave, solid
}
# Resolved by name against DJ_COLOR_PALETTE rather than hardcoded indices,
# so ENERGY_COLOR_NAMES above stays readable and safe even if the palette
# is ever reordered (it currently isn't, and shouldn't be -- see the
# append-only comment on DJ_COLOR_PALETTE -- but this costs nothing).
_dj_color_index_by_name = {c.name: i for i, c in enumerate(DJ_COLOR_PALETTE)}
ENERGY_COLOR_INDICES = {
    energy: [_dj_color_index_by_name[name] for name in names]
    for energy, names in ENERGY_COLOR_NAMES.items()
}

# ==========================================
# MIDI DECK-START SEQUENCE (Cue -> Play/Pause) -- Python_PMC_Port note map
# ==========================================
# Bug fix: TrackSearch (Next/Prev) can silently fail when the deck it's
# being sent to is paused/unstarted. drivers/deck_orchestrator.py primes
# the target deck with a strict Cue -> tick -> Play/Pause Note On/Off
# sequence on these PMC ports (Deck 1 on MIDI channel 1 / status 0x90,
# Deck 2 on channel 2 / status 0x91) before sending TrackSearch, so the
# deck is always in a responsive state.
#   Deck 1 Cue:        900C  (status 0x90, note 0x0C)
#   Deck 1 Play/Pause:  900B  (status 0x90, note 0x0B)
#   Deck 2 Cue:        910C  (status 0x91, note 0x0C)
#   Deck 2 Play/Pause:  910B  (status 0x91, note 0x0B)
MIDI_DECK_CUE_NOTE = {1: (0x90, 0x0C), 2: (0x91, 0x0C)}
MIDI_DECK_PLAY_NOTE = {1: (0x90, 0x0B), 2: (0x91, 0x0B)}

# Delay between the Cue send and the Play/Pause send in the deck-start
# sequence (the "small delay / frame tick" the hardware needs to register
# Cue before Play/Pause lands).
DECK_START_SEQUENCE_TICK_MS = 30

# ==========================================
# BRANDING TICKER (DJ mode, bottom panels)
# ==========================================
BRANDING_URL = "https://yannitellphotography.com/wp-content/dj/branding.txt"
BRANDING_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "branding_cache.txt")
BRANDING_FETCH_EVERY_N_DECK_CHANGES = 3
# First-launch-only bootstrap default -- once ANY value (this default, a
# remote fetch, or an operator edit) has ever been saved to
# BRANDING_CACHE_PATH, that on-disk value is authoritative forever after
# (see drivers/branding_engine.py) and the remote URL is never consulted
# again, so an operator's edit can never get silently clobbered.
BRANDING_DEFAULT_TEXT = "Trivia Nite"
BRANDING_FETCH_TIMEOUT_SECONDS = 4.0

# ==========================================
# ANNOUNCEMENT TAG-PHRASE TEXT (top-strip banner after a station
# announcement VO, drivers/announcement_engine.py) -- distinct from
# BRANDING_* above and from the unrelated /api/announcement/toggle route
# (drivers/auto_dj_engine.py's Auto-Announce on/off flag). Stored as CSV,
# not JSON/txt, specifically so a venue operator can hand-edit it outside
# the app (Excel/Sheets/Notepad) -- e.g. swap in "Enjoy A Beer At Joes!".
# Table schema (2026-08-10 redesign): one row per audio/announcements/
# file (filename,text,updated_at) -- not a single global value. See
# drivers/announcement_engine.py.
# ==========================================
ANNOUNCEMENT_TEXT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "announcements")
ANNOUNCEMENT_TEXT_CACHE_PATH = os.path.join(ANNOUNCEMENT_TEXT_DIR, "announcement_text.csv")
# Placeholder caption auto-assigned to any announcement file that doesn't
# have a real caption yet -- an obvious "someone needs to write this one"
# signal to the operator, editable later via the admin panel.
ANNOUNCEMENT_DEFAULT_TEXT = "GET READY"
ANNOUNCEMENT_BANNER_HOLD_SECONDS = 5.0

# ==========================================
# ERA TRIVIA SCHEDULING (drivers/factoid_engine.py "era" category)
# ==========================================
# Soft guarantee: by the Nth question of a game (state.game_question_count),
# if no "era" question has been served yet this game, promote one to the
# front of the queue if the async AI prefetch has produced one by then.
ERA_FORCE_AT_QUESTION_N = 3

# ==========================================
# IDLE MATRIX CYCLE (panels 3-6, DJ mode -- drivers/idle_cycle_engine.py)
# ==========================================
IDLE_START_GAME_SECONDS = 10.0
IDLE_LEADERBOARD_PAGE_SECONDS = 10.0
IDLE_DANCE_SECONDS = 10.0
IDLE_LEADERBOARD_PAGE_SIZE = 8
# GOAL PAGE: "ROUND N" / "<win score> pt to WIN" banner + top-4 scorecard
# (2 players per page, one player per panel-pair -- name on one panel,
# score on the panel beside it).
IDLE_GOAL_PAGE_SECONDS = 10.0
IDLE_GOAL_PAGE_SIZE = 2
IDLE_GOAL_PAGES_ENABLED = False   # retired 2026-12-02 (operator: too slow); the rank leaderboard stays

# Idle-animation theming (Beta-Fix Feature Set, 2026-08-12): the "dancing"
# phase's panels 3-6 pool splits into a GENERAL set (dots/lines/critters --
# no seasonal imagery, so they work under any theme) and per-theme sets
# (graphics/animations.py::IDLE_THEMES) that get layered on top of the
# general pool based on state.idle_theme. This list is the source of truth
# for valid theme names/order -- graphics/animations.py asserts its
# IDLE_THEMES dict has exactly these keys, and web/remote_server.py
# validates incoming admin-panel selections against it, so the two can't
# silently drift apart.
IDLE_ANIMATION_THEMES = ["Halloween", "Birthday", "Question Marks", "Technical Dreams", "Love",
                         "50s", "60s", "70s", "80s", "90s", "Dark"]
# Per-song theme (2026-10-11): a song's saved theme wins; otherwise, with
# auto on, a "dark" song gets Dark whatever its decade, then the release
# decade picks one (2026-10-13: 50s to 90s), then the energy tag (slow ->
# Love, fast -> Technical Dreams); anything else plays the general theme
# chosen in the admin panel. drivers/light_prefs_engine.py::resolve_idle_theme.
IDLE_THEME_BY_ENERGY = {"slow": "Love", "fast": "Technical Dreams", "dark": "Dark"}
IDLE_THEME_BY_DECADE = {1950: "50s", 1960: "60s", 1970: "70s", 1980: "80s", 1990: "90s"}
IDLE_THEME_ENERGY_BEFORE_DECADE = ("dark",)   # these energy tags outrank the decade
IDLE_THEME_AUTO_BY_ENERGY_DEFAULT = True
IDLE_THEME_GENERAL = "@general"   # saved per-song value: "use the general theme even if slow/fast"
# Technical Dreams demo's headline + scroller text, edited from the remote
# (graphics/technical_dreams.py; only non-default text is stored).
TD_TEXT_FILE = resource_path("technical_dreams_text.json")
IDLE_THEME_DEFAULT = "Question Marks"

# ==========================================
# LIVE ROUND CLOCK (drivers/live_round_engine.py): 30s question timeout +
# auto-grade once every connected phone-joined player has locked in.
# ==========================================
QUESTION_TIMEOUT_SECONDS = 30.0
TIMESUP_HOLD_SECONDS = 5.0
# The Mystery Band "Who is this?" identify question gets extra time on top
# of the standard 30s -- even with the transition-settle fix (drivers/
# mystery_band_engine.py), it's the very first thing clients see after a
# song change, arriving with less runway/attention than a mid-game
# question, so it gets a longer window as a deliberate buffer.
MYSTERY_QUESTION_TIMEOUT_SECONDS = 40.0
# A player counts as "connected" if /api/player/question polled within this
# many seconds -- play.html polls every 1.2s, so this is a generous ~4x margin.
CONNECTED_PLAYER_TIMEOUT_SECONDS = 5.0
# Reclaim a team (2026-11-18): a team whose phone hasn't checked in for this
# long (or never since a restart) is offered on the phone sign-up screen so its
# owner can take it back after a tunnel/address change or a lost tab.
RECLAIM_AWAY_SECONDS = 90.0

# ==========================================
# CONNECTION HEALTH (drivers/net_health_engine.py, 2026-10-18): phones report
# their poll round trips, the Pi pings its router + the internet. "bad" =
# admin banner, a blinking warning sign in panel 2's corner, and the next
# question waits for the network to recover (admin can CONTINUE ANYWAY).
# ==========================================
NET_HEALTH_ENABLED = True
NET_HOLD_QUESTIONS = True
NET_PING_INTERVAL_SECONDS = 3.0
NET_PING_WINDOW = 20                 # pings kept (~1 minute)
NET_INTERNET_PING_HOST = "1.1.1.1"
NET_PHONE_SLOW_MS = 1500             # one phone's median poll round trip: amber
NET_PHONE_BAD_MS = 3000              # red
NET_PHONE_SILENT_SECONDS = 6.0       # polls every 1.2 s; this long without one = "silent"
NET_PHONE_FORGET_SECONDS = 120.0     # silent this long = left the game
NET_MIN_PHONES_FOR_SYSTEM = 2        # whole-room judgements need at least this many phones
NET_SYSTEM_SHARE = 0.5               # this share of polling phones lagging = room-wide problem
NET_SILENCE_LOOKBACK_SECONDS = 20.0  # phones seen this recently count for "all went quiet at once"
NET_SILENCE_SHARE = 0.6
NET_ROUTER_LOSS_WARN = 0.05
NET_ROUTER_LOSS_BAD = 0.20
NET_INTERNET_LOSS_WARN = 0.10
NET_INTERNET_LOSS_BAD = 0.30
NET_INTERNET_SLOW_MS = 400
NET_TUNNEL_GRACE_SECONDS = 90.0      # after boot, before "tunnel down" counts
NET_RED_CONFIRM_SECONDS = 5.0        # trouble must last this long before warning
NET_GREEN_CONFIRM_SECONDS = 10.0     # and be gone this long before clearing

# ==========================================
# WIN SEQUENCE (drivers/win_sequence_engine.py): duck music, play applause,
# restore -- fires once a phone-joined player's score reaches GAME_WIN_SCORE.
# ==========================================
# Scoring is speed-based (2026-11-15): a right answer is worth
# SPEED_POINTS_MAX the instant the question opens, sliding down to
# SPEED_POINTS_MIN as the clock runs out (phones draw the same slide). The
# "Who is this?" question is worth IDENTIFY_POINTS_MULT x that, and the first
# right answer to it earns FIRST_CORRECT_BONUS_POINTS on top. Dance Medley
# statements pay MEDLEY_POINTS_CORRECT, or MEDLEY_POINTS_FIRST for the fastest.
# GAME_WIN_SCORE is in these points (about 16 average answers).
# Rounds (drivers/round_engine.py): a trivia round that nobody wins on points is ended when its songs
# run out. Song limit = songs needed to reach the goal at this many points per song, plus the spares.
ROUND_POINTS_PER_SONG_ESTIMATE = 150
ROUND_SAFETY_SONGS = 4
# "Wait, how much?" rounds: one Price Game question per song, this many per round unless the show says.
ROUND_PRICE_QUESTIONS_DEFAULT = 10
ROUND_PRICE_GAP_SECONDS = 4.0
ROUND_PRICE_STINGER_SECONDS = 5.0   # "Wait, how much?": the game music plays this long per question, then the playlist song comes back             # pause between one price question's end and the next
ROUND_PRICE_SETTLE_SECONDS = 8.0          # let a song be heard this long (and its announcement end) first
ROUND_PRICE_MIN_REMAINING_SECONDS = 50.0  # less song left than this: skip it, ask on the next one
ROUND_SPECIAL_START_DELAY_SECONDS = 5.0   # Fastest Finger: the intro starts this long into its round
# Fastest Finger intro (drivers/round_engine.py + graphics/matrix_canvas.py::_draw_ff_intro): the board
# wipes dark, gameMusic/fastestFinger.wav plays with the marquee's outer-edge movie chase, and these
# words appear on cue: (seconds into the wav, word, panel, align). Then it holds until the red panel
# button, NEXT TRACK on the admin page, or FF_INTRO_HOLD_SECONDS after the last word.
FF_INTRO_SOUND = resource_path("audio", "gameMusic", "fastestFinger.wav")
FF_INTRO_WIPE_SECONDS = 0.6
FF_INTRO_WORDS = ((1.235, "WHO", 1, "center"), (1.66, "HAS", 2, "center"), (2.769, "THE", 3, "left"),
                  (3.036, "FASTEST", 4, "right"), (3.770, "FINGER?", 6, "right"))
FF_INTRO_HOLD_SECONDS = 10.0
# "Wait, how much?" round intro (2026-11-20): same board wipe, marquee chase, word timing and hold as
# Fastest Finger, with gameMusic/waitHowMuch.wav. Word times are first estimates from the wav's
# loudness (bursts at 0.16 s and 1.10 s, the music kicks in at 1.68 s) -- adjust to taste.
WHM_INTRO_SOUND = resource_path("audio", "gameMusic", "waitHowMuch.wav")
WHM_INTRO_WORDS = ((0.16, "WAIT,", 1, "center"), (1.10, "HOW", 4, "center"), (1.68, "MUCH?", 6, "center"))
# ...and the round's decade ("1980s") lands on panel 5 this long into the wav (no decade = nothing).
WHM_INTRO_DECADE_AT = 2.4
WHM_INTRO_DECADE_PANEL = 5
# The playlist song comes back up this far into waitHowMuch.wav (8.9 s long), crossfading over its
# last second, so there's no silence while the board holds for the first question (2026-11-21).
WHM_INTRO_MUSIC_BACK_AT = 7.9   # (unused since 2026-11-26: the round's first song now waits for its first question)
WHM_INTRO_DELAY_SECONDS = 1.0   # "Wait, how much?" round start -> its intro (no song in between)
WHM_INTRO_MUSIC_BACK_SECONDS = 1.0
# "Wait, how much?" round up lights (2026-12-18, operator; drivers/lighting_engine.py::_render_whm):
# intro = bright white crash, quick fade to green, green fades to black by this fraction of the jingle;
# a question = slow fade up to white; between questions = fade into the music's pattern.
WHM_INTRO_TRACK_SECONDS = 8.94          # waitHowMuch.wav
WHM_LIGHT_CRASH_SECONDS = 0.15
WHM_LIGHT_TO_GREEN_SECONDS = 0.6
WHM_LIGHT_BLACK_AT_FRACTION = 0.75      # black with 25% of the jingle still to go
WHM_LIGHT_TO_WHITE_SECONDS = 4.0
WHM_LIGHT_TO_PATTERN_SECONDS = 3.0
ROUND_END_BEFORE_SONG_END_SECONDS = 25
# Solo challenges (drivers/solo_challenge.py): all or nothing on the team's night score (floored at 0).
SOLO_STAKES = 1500
# Cliffhanger's stakes (2026-11-29, operator): a win is worth ENOUGH TO WIN THE NIGHT -- the gap to the
# best other team's night score plus one, rounded up to CLIFF_STAKES_ROUND_TO, at least CLIFF_STAKES_MIN
# (a team already in the lead) -- and a loss takes the same amount off, down to zero. Set when the
# challenge starts.
CLIFF_STAKES_ROUND_TO = 100
CLIFF_STAKES_MIN = 100
CLIFF_STAKES_MAX = 500           # 2026-12-12 (operator): never worth more than this, win or lose
CLIFF_TALLY_SECONDS = 9.0        # the closing score tally (like Tipsy Simon's) before the round ends
SOLO_SIMON_WIN_ROUNDS = 10      # Simon challenge: clear this many rounds to win
# Tipsy Simon ROUND (2026-12-12, drivers/simon_round.py): GET READY transition -> the Simon jingle
# ("IT'S SIMON!") -> a playlist song starts under -> "1 UP" / panel 3 "GO!" (green) -> play until a
# miss -> the score -> music back to full -> intermission.
SIMON_ROUND_POINTS = 100              # per round cleared (2026-12-13: a flat 100 x the rounds cleared)
SIMON_ROUND_DOUBLE_AFTER = 10         # (retired 2026-12-13 -- kept for old callers; no double points now)
# Tipsy Simon game over (2026-12-13, operator): [X DETHRONED!] -> the team + a dinged score tally -> GAME OVER
# (3 flashes, panels 3+4) -> NEW PLAYER? (yellow NO panel 5 / blue YES panel 6). YES = another game, NO = round over.
SIMON_DETHRONE_SECONDS = 6.0          # the "X DETHRONED!" spread / flash / wipe
SIMON_TALLY_STEP_MAX = 0.28           # a ding per round counted up, at most this far apart...
SIMON_TALLY_COUNT_MAX_SECONDS = 4.0   # ...and the whole count-up no longer than this
SIMON_TALLY_HOLD_SECONDS = 3.0        # the landed score stays up this long ("a moment passes")
SIMON_GAMEOVER_SECONDS = 3.0          # GAME OVER flashes three times
SIMON_NEW_PLAYER_WAIT_SECONDS = 60.0  # NEW PLAYER? with no answer counts as NO
SIMON_ROUND_MUSIC_DUCK_PCT = 0.15     # music under the game, share of the master volume
SIMON_ROUND_SOUND_VOLUME = 1.0        # Simon beeps / jingle in a round (SIMON_SOUND_VOLUME elsewhere)
SIMON_ROUND_FINAL_SECONDS = 9.0       # the closing score screen
SIMON_ROUND_START_DELAY = 3.0         # after the round begins, before the jingle (GET READY transition first)
SIMON_ROUND_START_WAIT_MAX = 25.0     # ...but never wait longer than this for the transition to clear
SOLO_RESULT_SECONDS = 10.0      # the result stays on the LEDs / phones this long
# Cliffhanger (drivers/cliffhanger_engine.py, TV art in graphics/rig_view.py::_draw_cliff)
CLIFF_SONGS = 5                 # 2026-11-20: 3 -> 5 so the years off compound
CLIFF_SPACES = 25               # more than this many years off in total = he falls (the art's 0-25 ruler)
CLIFF_OVERHANG_SPACES = 0.4     # a fall: he walks this far past the last space before dropping
CLIFF_SECONDS_PER_SPACE = 2.0
CLIFF_FALL_SECONDS = 3.0        # the tumble before the result
CLIFF_NEXT_SONG_SECONDS = 4.0
CLIFF_BUZZ_SECONDS = 1.4        # a wrong guess: buzzer.wav (1.2 s) plays this long before the climb starts   # after a climb, the next song starts on its own this long later
CLIFF_CLIMB_SOUND = resource_path("audio", "gameMusic", "cliffhanger.wav")
# TV climb camera (graphics/rig_view.py, 2026-11-26): zoom in on the climber and follow him during a
# climb so the back of the room can see, then back out.
CLIFF_CAM_ZOOM = 5.0            # about four ruler marks across the screen (operator photo, 2026-11-26)
CLIFF_CAM_EASE_SECONDS = 1.0    # zoom-out glide (going in is a cut, 2026-11-27)
CLIFF_CAM_CUT_OUT = False       # True: coming back out is a cut too
CLIFF_CAM_HOLD_SECONDS = 1.5    # stay zoomed this long after he stops, then back out
# Original vector art (2026-11-27, tools/make_cliff_art.py): the mountain (with the CLIFF_HEADROOM sky built
# in) and the climber, drawn sharp at any zoom.
CLIFF_ART_BG = resource_path("graphics", "art", "cliffhanger_bg.svg")
CLIFF_ART_CLIMBER = resource_path("graphics", "art", "cliffhanger_climber.svg")
CLIFF_CAM_ART_SCALE = 4.0       # the close-up copy of the mountain is drawn this much larger than the fitted view
# Art coordinates (911x527 image): the ruler's 0 tick, one ruler mark's step, and the climber
# sprite's top-left relative to the tick he stands on. The art's ruler runs 0-25 to the cliff edge,
# so each of the 10 spaces is 2.5 ruler marks.
CLIFF_RULER_ZERO = (78.75, 456.0)
CLIFF_RULER_STEP = (30.37, -16.96)
CLIFF_MARKS_PER_SPACE = 1.0     # one ruler mark per space
CLIFF_HEADROOM = 76             # art px of extra sky added above the art so the climber's head fits at 22-25
CLIFF_CLIMBER_OFFSET = (-26.0, -86.0)   # the last song of a round ends the round this long before it finishes
# Cliffhanger rounds' pregame + BEGIN GAME (2026-11-22, drivers/cliffhanger_engine.py::pregame_*).
CLIFF_TITLE_TEXT = "Cliffhanger!"          # panels 1+2 during the pregame (62 px of the 64)
CLIFF_TITLE_WIPE_SECONDS = 0.6             # the title wipes in left to right
CLIFF_TITLE_CHASE_SPACING = 3              # marquee movie chase around panels 1+2: a lamp every ~3rd bulb
CLIFF_TITLE_CHASE_STEP_SECONDS = 0.11      # ...moving one bulb this often
CLIFF_PREGAME_FADE_FRACTION = 0.25         # FADE MUSIC: the volume drops to this share of its setting
CLIFF_PREGAME_FADE_SECONDS = 2.0
# BEGIN GAME: one word per panel (panel, word), wiped in left to right, held this long on the LEDs
CLIFF_QUESTION_WORDS = ((1, "WHAT"), (2, "YEAR"), (3, "DID"), (4, "THIS"), (5, "SONG"), (6, "DEBUT?"))
CLIFF_QUESTION_WIPE_SECONDS = 0.8
CLIFF_QUESTION_LED_SECONDS = 8.0
CLIFF_TV_BOARD_SECONDS = 4.0               # the TV shows the board (the question) this long...
CLIFF_TV_FADE_SECONDS = 1.2                # ...then fades smoothly to the mountain
# 2026-11-23: each Cliffhanger song starts at its chorus -- the song's saved medley clip, else the
# analysed hook (medley_analysis.json); a song with neither starts this far through.
CLIFF_CHORUS_FALLBACK_FRACTION = 0.40
CLIFF_CHORUS_MIN_LEFT_SECONDS = 30.0       # a chorus closer than this to the end isn't used (fallback instead)
# Silence + START SONG (2026-11-29, operator): the game starts in silence and each song waits for the
# host's START SONG on /cliff, plays this long from its chorus, then is cut off abruptly (CUT SONG cuts
# it sooner); the player answers in silence.
CLIFF_PLAY_SECONDS = 15.0
# START SONG: the song comes straight in. Must stay well above 0.1 s: the mixer starts every song with
# its own 0.1 s fade-in and, when that ends, puts the channel back to the volume it had at play time
# (0) -- a 0.1 s crossfade finished at the same moment and lost, leaving the song silent (2026-11-29).
CLIFF_START_FADE_SECONDS = 0.35
CLIFF_CUT_SECONDS = 0.1                    # the cut: a dead stop (0.1 s is the mixer's click-free minimum)
CLIFF_SILENCE_FADE_SECONDS = 0.5           # BEGIN GAME: the round's music drops out this fast
CLIFF_START_TIMEOUT_SECONDS = 20.0         # a song that hasn't started by then gets START SONG back
# AUTO HOST (2026-11-23, beta / timing tests with nobody on /cliff): BEGIN GAME this long after the
# pregame comes up (lowest team); each song gets START SONG this long after it's cued and is "guessed"
# this long after the cut -- the real year off by a random medium-player amount (|normal(0, SD)| years,
# rounded). Switched on /cliff; the setting is kept in cliff_auto_host.json.
CLIFF_AUTO_BEGIN_SECONDS = 15.0
CLIFF_AUTO_START_SECONDS = 3.0
CLIFF_AUTO_GUESS_SECONDS = 6.0             # after the cut (was 25 s after the song started)
CLIFF_AUTO_GUESS_SD_YEARS = 5.0
CLIFF_AUTO_HOST_FILE = "cliff_auto_host.json"
SPEED_POINTS_MAX = 100
SPEED_POINTS_MIN = 25
IDENTIFY_POINTS_MULT = 2
# "Wait, how much?" round (2026-11-21): a price question pays 3x (300 very quick down to 75), plus the
# first-right bonus, so a team that's usually right reaches a 1000-1500 goal in about 10 questions or
# fewer (a quick, sharp team in 4-6). Phones' points slide shows the same 300 -> 75.
ROUND_PRICE_POINTS_MULT = 2   # 2026-11-24: was 3 (rounds often ended after 4 of 10 questions)
FIRST_CORRECT_BONUS_POINTS = 50
MEDLEY_POINTS_CORRECT = 50
MEDLEY_POINTS_FIRST = 100
# Fastest Finger speed bonus (2026-11-24): every correct tap also earns up to MEDLEY_SPEED_BONUS_MAX,
# sliding to 0 over MEDLEY_SPEED_BONUS_WINDOW_SECONDS after the answers open (rounded to 5s).
MEDLEY_SPEED_BONUS_MAX = 50
MEDLEY_SPEED_BONUS_WINDOW_SECONDS = 6.0
GAME_WIN_SCORE = 1000
# A win score saved below this was set in the old 1-point-per-answer scale
# (show_library.py multiplies it up).
LEGACY_WIN_SCORE_BELOW = 100
LEGACY_WIN_SCORE_FACTOR = 100

# Category rounds (drivers/category_round_engine.py): the next few songs all
# come from one decade/genre, with the category named on the phones.
# Lobby poll (2026-11-17): a light vote shown on phones while waiting between
# questions; teaches the buttons and fills dead time. One poll per
# LOBBY_POLL_MINUTES, rotating through this list (a third item of True shows
# that poll only once per app run). [] turns it off.
LOBBY_POLLS = [
    ("Best karaoke move?", ["Power ballad", "Rap verse", "Duet with a stranger", "Never again"]),
    ("Which decade had the best music?", ["70s", "80s", "90s", "2000s"]),
    ("Pick a road-trip band", ["Fleetwood Mac", "Journey", "Queen", "Foo Fighters"]),
    ("Guilty pleasure?", ["Boy bands", "Disco", "Country", "Pop punk"], True),   # True = shown once, then dropped
]
LOBBY_POLL_MINUTES = 8
# Shown under the phone lobby ("Follow us ... for sneak peeks"); "" hides it.
SOCIAL_HANDLE = ""

CATEGORY_ROUND_SONGS = 4          # default songs per category round
CATEGORY_MIN_LIBRARY_SONGS = 6    # a category needs at least this many songs to be offered
APPLAUSE_DIR = resource_path("audio", "applause")
WIN_DUCK_LEVEL_PCT = 30     # the round-win applause duck: this share (%) of the show's volume (2026-12-18; was an absolute level)
# 2026-12-17 (operator: "the winner is declared before the answer is shown"): the question that
# reaches the goal shows its answer (board + phones) this long, THEN the win: duck, big win sound + claps.
WIN_ANSWER_SHOW_SECONDS = 4.0
WIN_DUCK_TWEEN_SECONDS = 1.0
WIN_RESTORE_TWEEN_SECONDS = 1.0
NEW_GAME_BANNER_SECONDS = 3.0

# Post-win intermission (2026-08-11): once the win sequence (duck+applause+
# restore) finishes, the game stops for this many minutes before the next
# one can start -- operator-adjustable via the admin panel, same pattern as
# GAME_WIN_SCORE. Music keeps playing normally; only the mystery "Who is
# this?" teaser is suppressed for the duration.
INTERMISSION_MINUTES_DEFAULT = 5

# Intermission auto-next watchdog (drivers/win_sequence_engine.py): Auto-DJ's
# own duration-based timer (drivers/auto_dj_engine.py) keeps running
# unmodified through intermission -- this is a backstop, not the primary
# mechanism. How far past a song's own AUTODJ_PRE_SWITCH_SECONDS trigger
# point (i.e. how overdue) before the watchdog forces a transition itself
# rather than risk sitting in dead air during a break nobody's actively
# watching.
INTERMISSION_AUTO_NEXT_GRACE_SECONDS = 20.0
BRANDING_OVERLAY_INTERVAL_SECONDS = 20.0
BRANDING_OVERLAY_DURATION_SECONDS = 5.0

# ==========================================
# OFFLINE QUIZ FALLBACK
# ==========================================
FALLBACK_QUESTIONS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fallback_questions.json")

# ==========================================
# "PRICE GAME" BONUS ROUND
# ==========================================
# Trigger: the AI-tagged "release_year" on a track's trivia questions (see
# drivers/factoid_engine.py's release_year JSON field) falling in this range
# arms the Btn5+Btn6 hold-combo override (inputs/gamepad.py::
# force_price_game()) -- it fires a DMX strobe + on-screen banner, then a
# decade-specific pricing trivia question fetched live from the AI
# (drivers/price_game_engine.py). Any decade qualifies, including the
# current one -- this is just a sanity floor/ceiling (matches
# drivers/factoid_engine.py::_parse_release_year's own bounds), not a
# 70s/80s-only restriction. A plain Btn6 tap ignores this entirely and
# always draws from the local price_game_bank.csv instead (see
# PRICE_GAME_BANK_PATH below, drivers/price_bank_engine.py) -- guaranteed
# to work regardless of whether the AI ever tagged this track's era.
PRICE_GAME_MIN_YEAR = 1950
PRICE_GAME_MAX_YEAR = time.localtime().tm_year
PRICE_GAME_STROBE_SECONDS = 1.5
PRICE_GAME_BANNER_SECONDS = 2.0
PRICE_GAME_QUESTION_TIMEOUT_SECONDS = 8.0

# ==========================================
# DJ MODE "MYSTERY BAND" TEASER
# ==========================================
# On a new track by an artist not yet asked about this session, panels 1+2
# hide the title behind a "Who is this?" teaser -- staged per
# drivers/mystery_band_engine.py::reveal_stage() and the MYSTERY_SPARKLE_/
# MYSTERY_SOLID_/MYSTERY_CASCADE_STEP_SECONDS constants below -- for
# MYSTERY_REVEAL_TIMEOUT_SECONDS. If Game Mode isn't entered in that
# window, the title reveals with a slow invert-color blink for
# MYSTERY_REVEAL_BLINK_SECONDS before standard DJ mode resumes. See
# drivers/mystery_band_engine.py.
# 2026-11-14: was a flat 15.0, but phones are told the full
# MYSTERY_QUESTION_TIMEOUT_SECONDS (40s) -- the board force-graded the question
# while every client's bar still showed better than half the time left.
# One clock now: the board's reveal timeout IS the phones' deadline.
MYSTERY_REVEAL_TIMEOUT_SECONDS = MYSTERY_QUESTION_TIMEOUT_SECONDS
MYSTERY_REVEAL_BLINK_SECONDS = 3.0
MYSTERY_REVEAL_BLINK_PERIOD_SECONDS = 0.8
# Ordinary wrong answers (2026-12-01): library artists with a song in the right answer's own decade; this
# share of them from the decade before or after instead, for variety.
MYSTERY_NEIGHBOR_DECADE_CHANCE = 0.25
# Out-of-era wrong answers (2026-12-01): on this share of "Who is this?" questions one wrong choice
# (sometimes two) is a famous act that could not have made the song -- dead before its decade, or not
# yet recording (often not yet born). The acts are in drivers/era_decoys.py. 0.0 = never, 1.0 = always.
MYSTERY_ERA_DECOY_CHANCE = 0.35
MYSTERY_ERA_DECOY_SECOND_CHANCE = 0.3   # of those questions, how many get two of them

# "Who is this?" reveal timing rewrite (2026-09-16): rather than the flat
# qmark-cycle above, panels 3-6 now cascade in one option at a time, in
# button order (config.SIMON_HW_COLOR_ORDER), while panels 1+2 step through
# a sparkle "Who is this?" -> solid "Is this:" beat first -- see
# drivers/mystery_band_engine.py::reveal_stage(). Purely additive to the
# timing above: MYSTERY_REVEAL_TIMEOUT_SECONDS is still the total unanswered
# budget: SPARKLE + SOLID + 3 * CASCADE_STEP (~6.1s) is spent revealing the
# 4th and final option, leaving most of the remaining 15s for people to
# actually answer, same total window as before this reveal was staged.
MYSTERY_SPARKLE_SECONDS = 1.5       # "Who is this?" sparkle
MYSTERY_SOLID_SECONDS = 1.0         # "Is this:" beat, nothing revealed yet
MYSTERY_CASCADE_STEP_SECONDS = 1.2  # time between each option's reveal

# Same per-option cascade build-up (matrix: options appear one at a time;
# marquee: theater-chase in that panel's own button color -- see
# drivers/factoid_engine.py::question_reveal_count(), graphics/
# matrix_canvas.py::_render_quiz_mode(), drivers/wled_engine.py::
# _apply_question_marquee()), now applied to EVERY Game Mode question
# (2026-09-18), not just the once-per-song mystery teaser above. No
# sparkle/solid pre-roll here -- a normal question's own text already
# displays immediately, there's no "Who is this?" suspense to build
# first -- and the per-option step is deliberately much shorter than
# MYSTERY_CASCADE_STEP_SECONDS (1.2s) since this now happens far more
# often than once per song: 4 options fully revealed in ~1.4s total
# instead of the mystery reveal's ~7.3s.
QUESTION_CASCADE_STEP_SECONDS = 0.35

# Question-priority hierarchy for the questions queued after the forced
# "identify this band" question, once Game Mode is entered from a live
# Mystery Band window. Categories not listed here (e.g. career-stat,
# song-meaning) sort after all of these, in their original queue order.
MYSTERY_CATEGORY_PRIORITY = {"geography": 0, "date": 1, "true_false": 2, "real_name": 3}

# Solo (no registered players) "score for fun at the panel" mode
# (2026-09-17, operator feedback): drivers/factoid_engine.py::
# advance_to_next_queued_question() skips any queued question whose
# category is in this set when nobody's registered -- someone standing
# right up against an 18px matrix panel has a much more limited view than
# a phone screen, so open-ended categories like "song_meaning" ("what is
# this song about?") read as too long/hard to size up at a glance. Left in
# the queue rather than discarded, so a player joining mid-track still
# gets the full, unfiltered multiplayer queue (that's "fine" there per the
# same feedback -- phones have room for the longer text).
PANEL_SOLO_EXCLUDED_CATEGORIES = {"song_meaning"}

# ==========================================
# PRICE GAME MODE: BACKGROUND MUSIC + MIDI FADER DUCK
# ==========================================
# On entering the 70s/80s Price Game (drivers/price_game_engine.py), a
# random background bed plays and the DJ controller's channel1/channel2
# faders (MIDI CC#11/CC#12 -- the same CCs handle_dj_volume() already
# drives) smoothly tween to 0%. This is an independent safety cap on top
# of the round's own state machine: whichever comes first -- the round
# naturally returning to DJ mode, an early Btn7 exit, or this timeout --
# fades the music back out and restores the faders to state.music_volume
# (the DJ's last stored volume, 100% by default at launch).
PRICE_GAME_AUDIO_MAX_SECONDS = 45.0
PRICE_GAME_AUDIO_TWEEN_SECONDS = 1.5
# Directory, not a fixed file list (2026-08-12 -- moved off a hardcoded
# 3-file list in audio/sound_effects/ that had silently drifted out of
# sync with what was actually on disk there, a 4th and 5th track sitting
# unused in a separate audio/Game_music/ folder). audio/audio_engine.py::
# _pick_game_music() globs this directory for every *.wav in it and deals
# through them like a shuffled deck (see drivers/deck_orchestrator.py::
# _pick_announcement(), the same pattern already used for announcements),
# so dropping a new track in this folder picks it up automatically with no
# code change, and the tracks don't have to follow any particular naming
# convention.
GAME_MUSIC_DIR = resource_path("audio", "gameMusic")

# The instant a Price Game question is graded (drivers/price_game_engine.py
# ::end_price_game_audio_on_answer, called from inputs/gamepad.py::
# grade_quiz_selection), the bed fades out fast and the channel faders tween
# back up quickly -- brisker than the normal PRICE_GAME_AUDIO_TWEEN_SECONDS
# duck/restore used on the intro/timeout/abort paths.
PRICE_GAME_BRISK_FADE_MS = 400
PRICE_GAME_BRISK_FADER_TWEEN_SECONDS = 0.6

# ==========================================
# PRICE GAME MODE: PRODUCT CATEGORY ROTATION (Haiku prompt)
# ==========================================
# Rotated round-robin (by session-wide Price Game occurrence count, see
# drivers/price_game_engine.py::start_price_game) so consecutive rounds
# don't keep landing on the same item type (e.g. cosmetics every time).
# Price Game board layout. The banner is only ROW_WIDTH (64px) across and
# the item name gets one line of it, so the AI is asked for an abbreviated
# name ("Doz. Eggs", "Gal. Gas") rather than a full one -- the display
# hard-truncates anything longer instead of scrolling it, since a moving
# line is unreadable in the second or two the room gets to look at it.
PRICE_GAME_ITEM_MAX_CHARS = 12
# At/above this price the cents are dropped ($149.99 -> $149): on a 32px
# panel the extra glyphs were what pushed prices into scrolling.
PRICE_GAME_WHOLE_DOLLAR_MIN = 100.0

# Hand-editable local question bank (drivers/price_bank_engine.py): one row
# per year from PRICE_GAME_MIN_YEAR to PRICE_GAME_MAX_YEAR (2026-08-12 --
# generated once via a one-off script, editable afterward like
# light_prefs.csv/announcement_text.csv). This is what Btn6 draws from now --
# it never touches the network, so it can't fail/fall back into a Mystery
# Band question the way the old AI-fetch-dependent Price Game path could.
# See PRICE_GAME_CATEGORIES below for the AI-fetch path's own category list
# (still used by the web remote's "Force Game Mode -> Price Game" control).
PRICE_GAME_BANK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "price_game")
PRICE_GAME_BANK_PATH = os.path.join(PRICE_GAME_BANK_DIR, "price_game_bank.csv")
# Bank rows whose product contains one of these words are never asked (2026-11-21: rent depends on
# where you live). Matched as whole words, case-insensitive, on the product and short name.
PRICE_GAME_EXCLUDE_WORDS = ("rent",)
# 2026-11-21: the choices are rounded to clean numbers (cents in 5s, then quarters, half dollars,
# whole dollars, $5s, $10s ... by size -- see drivers/price_bank_engine.py::_tidy_choices) and kept
# clearly apart: at least $1 apart once the right price is $3 or more. The right price is rounded the
# same way, so it may be fudged by a few percent.
PRICE_GAME_TIDY_CHOICES = True
PRICE_GAME_BALANCED_CHOICES = True   # 2026-12-12: right price lowest / middle / highest equally often
NUMBER_CHOICES_BALANCED = True       # 2026-12-12: same for number trivia answers (drivers/number_choices.py)
# 2026-11-29: under $1 everything snaps to the nickel EXCEPT items whose exact penny price people
# remember (a 29-cent stamp). Whole-word match on the product / short name.
PRICE_GAME_PENNY_EXACT_WORDS = ("stamp",)

PRICE_GAME_CATEGORIES = [
    {
        "label": "Household Goods",
        # "Paper towels" deliberately left off this list (2026-08-12) --
        # reported as the AI's default go-to pick almost every round
        # despite the other examples listed alongside it.
        "examples": "laundry detergent, dish soap, trash bags, a light bulb, a bar of hand soap, a roll of postage stamps",
    },
    {
        "label": "Pantry / Groceries",
        "examples": "a pound of ground hamburger, a gallon of milk, a box of cereal, a can of coffee, a loaf of bread, a dozen eggs",
    },
    {
        "label": "Entertainment / Electronics",
        "examples": "a color television set, a home stereo system, an LP vinyl record, a Walkman, a pack of batteries, a blank VHS tape",
    },
    {
        "label": "Apparel / Footwear",
        "examples": "a pair of name-brand sneakers, a pair of denim jeans, a t-shirt, a winter coat",
    },
    {
        # New category (2026-08-12), covering the classic "cost of living"
        # / economic-benchmark items requested directly -- gas, cars, and
        # other big-ticket everyday-economy staples that don't fit neatly
        # into the categories above.
        "label": "Big-Ticket / Cost of Living",
        "examples": "a new car, a gallon of gasoline, a movie theater ticket, a monthly apartment rent, a new home, a fast food combo meal",
    },
]

# Once a specific product (e.g. "Gallon of Milk") has been asked about in a
# Price Game question, it's excluded from the prompt's candidate pool for
# this many subsequent trivia rounds (state.quiz_score_total-counted, i.e.
# any graded question -- not just Price Game rounds). See
# drivers/price_game_engine.py's product-history cooldown.
PRICE_GAME_PRODUCT_COOLDOWN_ROUNDS = 20

# ==========================================
# AUTO-DJ: TRACK-LENGTH AUTO-ADVANCE (Section 4)
# ==========================================
# Auto-DJ is on by default at launch; Gamepad Btn4 (inputs/gamepad.py,
# JOYBUTTONDOWN index 3, DJ mode only) toggles it. See drivers/auto_dj_engine.py.
AUTODJ_ENABLED_BY_DEFAULT = True
# Skip to the next song once all the track's questions are in and the leaderboard
# has been shown (cancels a running Simon game). Toggle on the web remote.
AUTO_ADVANCE_AFTER_QUIZ_BY_DEFAULT = True
# Linger slider on the remote (2026-11-08): once the quiz is done, wait this
# share of the song's remaining time before advancing. 0 = advance right
# away, 100 = play the song out to its normal end. Saved across restarts.
AUTO_ADVANCE_LINGER_DEFAULT_PCT = 0
AUTO_ADVANCE_LINGER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autoadvance_linger.json")

# Used when a track has no usable duration metadata (rekordbox.xml's
# TotalTime attribute, looked up via drivers/rekordbox_driver.py).
AUTODJ_DEFAULT_TRACK_SECONDS = 210.0  # 3.5 minutes

# A TotalTime value below this is treated as bogus/not-a-real-track
# metadata (e.g. a short SFX/jingle asset in the library) rather than
# trusted, and falls back to AUTODJ_DEFAULT_TRACK_SECONDS instead.
AUTODJ_MIN_PLAUSIBLE_DURATION_SECONDS = 30.0

# ==========================================
# POWER MONITOR (2026-08-17): BROWNOUT/UNDER-VOLTAGE LOGGING
# ==========================================
# Diagnostic aid for the occasional live-show brownout on the show Pi --
# drivers/power_monitor.py polls `vcgencmd get_throttled` on this interval
# and prints a timestamped line (captured into startup.log by pi_deploy/
# start.sh) the instant the Pi's own power-management chip reports an
# under-voltage condition, tagged with whatever track was playing at that
# moment. Lets a brownout be lined up against the "[AUTO-DJ] Tracking ..."
# lines already in the same log to check whether rapid track
# changes/seeks are actually the trigger. No-op on anything that isn't
# Linux with vcgencmd on PATH (the Windows dev machine included), so this
# is always safe to poll from main.py's loop regardless of host.
POWER_MONITOR_POLL_SECONDS = 2.0

# LED_BROWNOUT_GUARD_* removed 2026-09-02 -- was a field-emergency software
# mitigation (drivers/led_bridge.py dropped pixels on full/near-full-matrix
# flashes to cap simultaneous-LEDs-on current draw) for touring rig
# brownouts on an underpowered 5V supply. Superseded by installing the
# higher-wattage DC converter this was always meant to be a stopgap for
# (see the removed comment's own "the real fix is a beefier 5V supply"
# note) -- the matrix now renders whatever's commanded at full brightness,
# no pixel-dropping.

# ==========================================
# MAIN-LOOP STALL LOGGING (2026-08-19)
# ==========================================
# Diagnostic aid for the recurring ~4s LED-heartbeat/DMX-ready flapping on
# the show Pi (drivers/led_bridge.py's _HEARTBEAT_TIMEOUT_S window) --
# main.py times each stage of its per-frame loop (input processing, DMX
# render, LED matrix render/send, etc.) and prints a line naming the
# worst-offending stage the instant one iteration takes noticeably longer
# than its 25ms budget (40fps). The goal is to catch the NEXT occurrence
# with hard per-stage numbers in startup.log instead of having to infer
# which subsystem stalled from symptoms alone. 300ms is deliberately loose
# (12x the normal 25ms frame budget) so ordinary GC/scheduler jitter stays
# quiet and only a real stall -- this one's suspected to run ~4 FULL
# seconds -- actually logs.
MAIN_LOOP_STALL_WARN_SECONDS = 0.3

# Auto-advance transition sequence (station announcement + deck-start MIDI
# + TrackSearch) starts arming this many seconds before the calculated/
# fallback end of the track -- see drivers/auto_dj_engine.py::update() and
# the "STATION ANNOUNCEMENT VOICE-OVERS" section below for the rest of the
# overlapping-transition timing.
AUTODJ_PRE_SWITCH_SECONDS = 1.0

# Content-based cue-out (drivers/track_cue_engine.py, 2026-09-29): instead of
# waiting for the file's full length, the transition starts at the point the
# ending analysis picked -- after any closing hit, well into (not through)
# a long fade, never in trailing silence. AUTODJ_PRE_SWITCH_SECONDS is still
# the lead time before that cue (decode of the next track). Analysis results
# live in TRACK_CUES_FILE (built offline by tools/analyze_track_cues.py; new
# tracks missing from it are analyzed in the background). Hand overrides go
# in TRACK_CUE_OVERRIDES_FILE as {"file name.mp3": cue_seconds}.
TRACK_CUES_ENABLED = True
TRACK_CUES_FILE = "track_cues.json"
TRACK_CUE_OVERRIDES_FILE = "track_cue_overrides.json"

# Once the station announcement voice-over starts, the actual track
# transition (deck-start MIDI sequence + TrackSearch) fires this many
# seconds before the announcement clip finishes -- the announcement bridges
# the end of the outgoing track into the start of the next one.
AUTODJ_ANNOUNCE_LEAD_SECONDS = 2.0

# How long the "a ON" / "a OFF" toggle confirmation overlays panel 3.
AUTODJ_TOGGLE_OVERLAY_SECONDS = 1.5

# ==========================================
# AUTO-DJ: STATION ANNOUNCEMENT VOICE-OVERS
# ==========================================
# Auto-DJ track transitions overlay a station-announcement clip from this
# folder (drivers/deck_orchestrator.py::_pick_announcement()). Shuffled-deck
# selection, not independent random -- every clip plays once before any of
# them repeat, then the deck reshuffles and goes again.
ANNOUNCEMENTS_DIR = resource_path("audio", "announcements")

# Native playback library (replaces rekordbox.xml as the source of truth --
# see drivers/music_library.py). MUSIC_DIR holds the actual party library;
# SWEEPERS_DIR holds the short radio-style "whoosh" one-shots that lead into
# an announcement (audio/dj_engine.py::play_sweeper_and_announcement).
MUSIC_DIR = resource_path("audio", "music")
SWEEPERS_DIR = resource_path("audio", "sweepers")

# ==========================================
# YOUTUBE IMPORT (Library page, operator-only -- drivers/youtube_import_engine.py)
# ==========================================
# Audience song-request feature: paste a URL, a background job downloads +
# converts it with yt-dlp and drops the MP3 into MUSIC_DIR like any other
# upload. Rejected outright (no download attempted) if the source video
# runs longer than this -- keeps a mis-pasted URL (e.g. a full concert or
# a podcast) from tying up the import worker for several minutes mid-show.
YOUTUBE_IMPORT_MAX_DURATION_SECONDS = 1200  # 20 minutes
# Matches typical DJ-pool MP3 quality -- no reason to import at anything
# higher than what the rest of the library already sounds like.
YOUTUBE_IMPORT_MP3_QUALITY_KBPS = 192

# ==========================================
# HOT TRACK (audience YouTube import priority treatment, 2026-08-15)
# ==========================================
# Gate: the entire hot-track treatment (priority prefetch + confirmation
# flash + guaranteed fallback quiz + auto-cue) only applies if the
# CURRENTLY PLAYING track has at least this much runway left at the moment
# the import job starts (drivers/hot_track_engine.py::arm()). Below this,
# the import still happens, it just proceeds as a plain, unhurried library
# addition -- no priority prefetch, no flash, and no auto-cue-on-import.
HOT_TRACK_MIN_REMAINING_SECONDS = 90.0

# Cue-placement barrier, checked separately once the import is actually
# ready to cue (drivers/hot_track_engine.py::place_cue()): if fewer than
# this many seconds are left on the current track at that moment, the
# imported track does NOT jump the already-queued "next" pick -- it's
# placed in the slot AFTER that one instead (deck_orchestrator's 2-deep
# cue queue).
HOT_TRACK_CUE_BARRIER_SECONDS = 30.0

# Confirmation flash (graphics/matrix_canvas.py::_draw_hot_track_flash):
# 4 alternating reverse/normal phases of this length each -- 4x this is the
# total flash duration (1.0s at the default).
HOT_TRACK_FLASH_PHASE_SECONDS = 0.25

# ==========================================
# AUTO-ANNOUNCEMENT TOGGLE (Gamepad Btn1, DJ mode only)
# ==========================================
# On by default at launch; Gamepad Btn1 (inputs/gamepad.py, JOYBUTTONDOWN
# index 0, DJ mode only) toggles it. See drivers/auto_dj_engine.py.
AUTO_ANNOUNCE_ENABLED_BY_DEFAULT = True

# How long the "v ON" / "v OFF" toggle confirmation overlays panel 3.
AUTO_ANNOUNCE_TOGGLE_OVERLAY_SECONDS = 1.5

# ==========================================
# GAME SFX ADMIN TOGGLE (operator web remote)
# ==========================================
# Gates raw_ding/raw_buzzer/raw_bigwin/raw_coin/raw_buzz_short in
# inputs/gamepad.py -- lets the operator mute quiz sound effects for a
# quiet venue without touching the music deck volume. Since 2026-10-07 also
# the song-change and medley sweepers; the spoken VO is the separate
# ANNOUNCEMENTS checkbox (state.auto_announce_enabled).
SFX_ENABLED_BY_DEFAULT = True

# ==========================================
# DJ BRANDING ASSEMBLY ANIMATION (top strip, panels 1+2)
# ==========================================
# Shares BRANDING_OVERLAY_INTERVAL_SECONDS/BRANDING_OVERLAY_DURATION_SECONDS
# above for when it fires -- this just controls how long the fly-in/settle
# takes before the assembled string holds steady for the rest of that window.
BRANDING_ASSEMBLY_DURATION_SECONDS = 0.8

# ==========================================
# GAMEPAD BTN1/BTN3 TAP-VS-HOLD OVERLAYS (Feature Update)
# ==========================================
# Btn1 (index 0, DJ mode): tap toggles Auto-Announcement (unchanged).
# Holding past this threshold instead shows a live status overlay (star =
# questions available, dollar = Price Game available, red arrow = AI
# exhausted/no questions) on panel 3. See inputs/gamepad.py's
# _process_btn1_hold()/_handle_btn1_release().
BTN1_HOLD_THRESHOLD_SECONDS = 0.35

# On release of a genuine hold, the status overlay persists this long
# afterward instead of hiding immediately -- a quick re-tap of Btn1 during
# this window dismisses it early without toggling Auto-Announcement.
BTN1_HOLD_OVERLAY_PERSIST_SECONDS = 10.0

# Mid/Large pulse cadence for the two-frame star/dollar/arrow animations
# (graphics/animations.py: anim_bold_star / anim_bold_dollar / anim_arrow_down).
BTN1_STATUS_PULSE_INTERVAL_SECONDS = 0.35

# Btn3 (index 2, DJ mode): tap opens the QR remote-control popup. Holding
# past this threshold instead overlays the session's total AI token usage
# on panel 3, visible strictly while held (hides immediately on release).
BTN3_HOLD_THRESHOLD_SECONDS = 0.35

# ==========================================
# LOCAL WEB REMOTE SERVER (Feature Update)
# ==========================================
# FastAPI/uvicorn server (web/remote_server.py) serving the mobile remote
# control page. Triggered by a Btn3 tap (see above), which pops up a QR
# code (web/qr_popup.py) linking to http://<LAN_IP>:<WEB_REMOTE_PORT>.
WEB_REMOTE_PORT = 8765

# QR popup auto-dismisses after this long, or instantly on a second Btn3 tap.
QR_POPUP_AUTO_DISMISS_SECONDS = 10.0

# Remote's "-10 Seconds" Auto-DJ button: how far to pull the elapsed-track
# window forward (drivers/auto_dj_engine.py already reads
# state.auto_dj_track_started_at/duration every frame -- no new engine hook
# needed).
WEB_AUTODJ_SKIP_SECONDS = 10.0

# ==========================================
# STATIC QR / NON-WIFI GUEST ACCESS (2026-08-14)
# ==========================================
# The QR codes above (web/qr_popup.py, graphics/overlay_panel.py,
# /api/quiz/qr) normally encode http://<LAN_IP>:<WEB_REMOTE_PORT> -- fine
# for guests on the SAME WiFi as this machine, useless for anyone on
# cellular data or a venue with no WiFi at all, and it changes every
# venue/network so the QR can't be printed once and reused.
#
# drivers/tunnel_engine.py runs `cloudflared tunnel --url ...` as a
# background subprocess, giving the local web remote a public HTTPS
# address reachable from ANY network. Cloudflare's free "quick tunnel"
# mode needs no account/domain, but hands back a new random
# https://xxxx.trycloudflare.com URL every time it starts -- so instead of
# the QR encoding that directly, it encodes a URL on the OPERATOR'S OWN
# static web server (see cloudflare_redirect/ at the repo root, deployed
# separately) that 302-redirects to wherever the tunnel currently is.
# tunnel_engine.py reports the current tunnel URL to that redirector via a
# pre-shared-secret POST every time it changes, plus a periodic heartbeat.
#
# Leave the three URLs below blank to disable this entirely -- every QR
# call site falls back to the LAN-IP URL exactly as before this feature
# existed (see web/net_info.py::get_admin_url()/get_play_url()).
# Moved to triviacade.com/play/ 2026-10-10 (cloudflare_redirect/play/); the old
# yannitellphotography.com/trivia/ pages now just forward here.
TUNNEL_REDIRECT_ADMIN_URL = "https://triviacade.com/play/admin.php"
TUNNEL_REDIRECT_PLAY_URL = "https://triviacade.com/play/"
TUNNEL_REDIRECT_UPDATE_URL = "https://triviacade.com/play/update.php"
# End-of-night results copy (drivers/results_archive.py -> cloudflare_redirect/play/results.php):
# a player's results link keeps working after the show machine is off. "" = don't upload.
RESULTS_PUBLIC_URL = "https://triviacade.com/play/results.php"
RESULTS_KEEP_DAYS = 30

# Must match cloudflare_redirect/config.php's SHARED_SECRET exactly --
# pre-filled here and in that file so they match out of the box; change
# both together if you ever want to rotate it.
TUNNEL_REDIRECT_SECRET = "m8YaRwCJ_cmRybVu0VGhNbKuvyU9T_xqw4c79ZjXQlQ"

# How often tunnel_engine.py re-POSTs the current tunnel URL even when it
# hasn't changed, so cloudflare_redirect/'s staleness check (STALE_AFTER_
# SECONDS in its config.php) never times out while the app is running.
TUNNEL_HEARTBEAT_SECONDS = 60.0
TUNNEL_REPORT_RETRY_SECONDS = 5.0   # until the redirector accepts a new URL (cold boot), retry this often

# Backup-Pi failover (2026-11-08, drivers/failover_engine.py): the Pi running
# the show posts where it is to triviacade.com every few seconds; the other
# Pi shows that on its admin remote with TAKE CONTROL, which resumes on the
# next song. Only the Pi that owns the show points the QR redirect at itself.
# A Pi is the primary unless its failover_role.json (next to this file, not in
# git) says {"role": "backup", "name": "Backup Pi"}. Linux (the Pi) only.
FAILOVER_ENABLED = True
FAILOVER_URL = "https://triviacade.com/play/failover.php"
FAILOVER_REPORT_SECONDS = 5.0        # how often each Pi checks in
FAILOVER_ALIVE_SECONDS = 30          # a Pi silent longer than this counts as down (failover.php matches)
FAILOVER_ROLE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "failover_role.json")
FAILOVER_BACKUP_ADMIN_URL = "https://triviacade.com/play/backup.php"
# RESUME LAST SHOW (2026-11-12): this machine's own copy of where its last show
# got to, kept across a restart or power cut (drivers/failover_engine.py).
LAST_SHOW_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_show.json")

# Web Show Designer (2026-10-18): https://triviacade.com/play/designer/ -- make
# shows while the Pi is off. drivers/web_sync.py keeps it in step (Pi only);
# web/remote_auth.py uses the same password for the admin pages.
WEB_DESIGNER_URL = "https://triviacade.com/play/designer/"
WEB_DESIGNER_API_URL = "https://triviacade.com/play/designer/api.php"
WEB_SYNC_FIRST_DELAY_SECONDS = 20.0  # after boot, let WiFi/DNS settle first
WEB_SYNC_INTERVAL_SECONDS = 120.0
WEB_SYNC_EDIT_SETTLE_SECONDS = 4.0   # a local show edit syncs this long after the last change
WEB_PREVIEW_BITRATE = "24k"          # browser preview copies: Opus, mono
WEB_PREVIEW_PER_PASS = 3             # previews the Pi encodes + uploads per sync pass
ADMIN_SESSION_DAYS = 400             # an admin login lasts until logout or the rig's public IP changes

# Question master copy (2026-11-28): https://triviacade.com/play/questions/ holds
# THE copy of every question; each machine's track_cache.json is a working copy
# that drivers/question_sync.py keeps in step (every machine, not just the Pi).
QUESTION_SYNC_URL = "https://triviacade.com/play/questions/"
QUESTION_SYNC_API_URL = "https://triviacade.com/play/questions/api.php"
QUESTION_SYNC_FIRST_DELAY_SECONDS = 15.0
QUESTION_SYNC_INTERVAL_SECONDS = 60.0
QUESTION_SYNC_EDIT_SETTLE_SECONDS = 3.0
# A machine joining for the first time (no question_sync_state.json yet):
#   "merge" -- send everything it has; the server keeps what is new, takes
#              straight continuations, and lists real disagreements as conflicts
#   "take"  -- replace this machine's questions with the online copy (a backup
#              of the old file is kept). Default on Windows: the PC's copy is old.
QUESTION_SYNC_JOIN = "take" if os.name == "nt" else "merge"
# Deletes held back if one sync would remove more than this many questions
# (a damaged or emptied track_cache.json must never empty the master copy).
QUESTION_SYNC_MAX_DELETES = 25

# How long tunnel_engine.py waits before respawning cloudflared after it
# exits (e.g. launched before the network was up on a cold boot). Short
# enough to come back quickly once the network's actually ready, long
# enough not to hammer subprocess spawns during a longer outage.
TUNNEL_RETRY_SECONDS = 10.0

# Permanent named tunnel (2026-12-11): the rig serves at a fixed address
# instead of a new random trycloudflare name every start. Created on the rig
# with `cloudflared tunnel create triviacade-rig` + `tunnel route dns ...`;
# credentials live in ~/.cloudflared on the rig only. If the named tunnel
# fails TUNNEL_NAMED_FAILS_BEFORE_QUICK times in a row (or isn't set up on
# this machine), tunnel_engine falls back to a quick tunnel. "" = quick only.
TUNNEL_NAMED = "triviacade-rig"
TUNNEL_NAMED_URL = "https://play.triviacade.net"
TUNNEL_NAMED_FAILS_BEFORE_QUICK = 2

# Remote's "+10 Seconds" Auto-DJ button: how far to push the elapsed-track
# window back (i.e. buy the DJ more time before the auto-advance transition
# arms) -- the mirror image of WEB_AUTODJ_SKIP_SECONDS above.
WEB_AUTODJ_ADD_SECONDS = 10.0

# Web remote's "AUDITION ENDING" button: jumps the playing track to this many
# seconds before its transition point.
WEB_AUTODJ_AUDITION_LEAD_SECONDS = 15.0

# ==========================================
# WEB REMOTE: MANUAL GAME-MODE TRIGGER + CATEGORY SELECTOR
# ==========================================
# Host-facing labels for the remote's manual "force Game Mode" category
# picker, mapped to the internal category keys already used to tag queued
# questions (drivers/factoid_engine.py's "category" field) / the Price
# Game / Mystery Band engines. See inputs/gamepad.py::force_game_mode().
WEB_GAME_CATEGORIES = [
    {"key": "price_game", "label": "Price Game"},
    {"key": "geography", "label": "Geography"},
    {"key": "true_false", "label": "True/False"},
    {"key": "band_name", "label": "Band Name"},
]

# ==========================================
# GAMEPAD SHUTDOWN COMBO (Feature Update)
# ==========================================
# Holding physical Btn5 AND Btn2 (pygame JOYBUTTONDOWN indices 5 and 1)
# together for this many continuous seconds triggers a graceful app
# shutdown -- see inputs/gamepad.py::_process_shutdown_combo(). Moved from
# Btn5+Btn1 to Btn5+Btn2 (joypad remap) once Btn1's own tap/hold overlay
# handling made Btn1 too "busy" a button to also carry the shutdown combo.
# Index for Btn5 corrected 2026-08-14 for the Pi's controller (confirmed
# live via the console's "Raw Button Pressed" log): the physical L
# shoulder -- what this whole app calls "Btn5" -- reports as raw index 5
# under this controller's Linux/SDL2 driver, not 4 like it did on Windows.
# See the same note by SI_EXIT_BUTTONS in the SPACE INVADERS section for
# the full story (Select/Start shifted even further, to 9/10).
SHUTDOWN_COMBO_BUTTONS = (5, 1)  # physical Btn5, Btn2
SHUTDOWN_COMBO_HOLD_SECONDS = 5.0

# ==========================================
# FORCE PRICE GAME COMBO
# ==========================================
# Holding physical Btn5 AND Btn6 (pygame JOYBUTTONDOWN indices 5 and 6 on
# this controller -- see the SHUTDOWN_COMBO_BUTTONS note above)
# together for this many continuous seconds force-starts a Price Game round
# -- see inputs/gamepad.py::_process_force_price_game_combo()/
# force_price_game(). A joystick X- axis long-press was tried first and
# reverted: the X-axis is edge-triggered straight to "Next Track" the
# instant it crosses the hold threshold, in the same JOYAXISMOTION handler,
# before any hold-duration check could ever tell a tap from a hold -- so
# holding it also fired an unwanted, audience-visible track transition
# every time. A two-button combo (same shape as the shutdown combo above)
# has no such side effect once each button's own individual tap action is
# suppressed while the other combo button is held (see the combo-forming
# check in inputs/gamepad.py's JOYBUTTONDOWN handling).
FORCE_PRICE_GAME_COMBO_BUTTONS = (5, 6)  # physical Btn5, Btn6
FORCE_PRICE_GAME_COMBO_HOLD_SECONDS = 2.0

# ==========================================
# WESTMINSTER "BAT CLOCK" TOP-OF-HOUR EVENT (Feature Update)
# ==========================================
# Automated top-of-the-hour show sequence (plus a manual test trigger from
# the desktop overlay panel and the web remote) -- see
# drivers/westminster_engine.py. Matrix phase machine: flash -> particle
# scatter -> digital time readout (kept abstract/simple rather than a
# literal analog clock face, since the rig is a 64x56 red-only LED matrix).
# Retired 2026-10-28 at the user's request: False stops the top-of-hour
# trigger and the test triggers. The code is kept; set True to bring it back.
WESTMINSTER_ENABLED = False
WESTMINSTER_FLASH_SECONDS = 0.4
WESTMINSTER_PARTICLE_SECONDS = 1.5
WESTMINSTER_READOUT_SECONDS = 4.0
WESTMINSTER_PARTICLE_COUNT = 24
WESTMINSTER_PARTICLE_SPEED_PX_PER_SEC = 22.0

# ==========================================
# SECONDARY HDMI FULLSCREEN MATRIX DISPLAY (FALLBACK CANVAS) (Feature Update)
# ==========================================
# The physical ESP32 LED matrix panels are sometimes unavailable for a show,
# so this opens a second, independent pygame window (via pygame._sdl2.video.
# Window -- pygame-ce supports true multi-window SDL2 sessions, unlike the
# single pygame.display.set_mode() window graphics/matrix_canvas.py already
# owns for the dev overlay simulator) dedicated to a high-visibility, scaled
# render of the same LED matrix output for an external monitor/projector.
# See graphics/secondary_canvas.py.
SECONDARY_CANVAS_ENABLED = True

# Exact window caption of the fallback display -- kept distinct from
# CANVAS_WINDOW_TITLE (the primary dev-overlay simulator) so the two are
# never confused by an operator's taskbar/alt-tab list.
SECONDARY_CANVAS_WINDOW_TITLE = "LED Matrix -- Fallback Display"

# Multi-monitor auto-placement: if a second monitor (Index 1, i.e. any
# monitor besides the primary -- see graphics/secondary_canvas.py::
# _get_monitor_rects()) is detected, the fallback canvas automatically opens
# borderless-fullscreen on it. With only one monitor connected, it instead
# stays off entirely unless this is flipped True, in which case it opens as
# a small movable/resizable window on the single monitor instead (useful for
# testing the fallback canvas on a dev machine with no second display).
SECONDARY_CANVAS_SHOW_ON_SINGLE_MONITOR = False

# Windowed fallback size (single-monitor case only) -- kept at the matrix's
# native 8:7 aspect ratio (MATRIX_WIDTH:MATRIX_HEIGHT = 64:56) at a 15x
# integer pixel scale so the LED-pixel look stays crisp even in dev testing.
SECONDARY_CANVAS_WINDOWED_SIZE = (960, 840)

# LED-pixel aesthetic: draws a thin dark gap between each scaled LED cell
# (same idea as PIXEL_SCALE/GAP on the primary simulator) so the fullscreen
# render still reads as a matrix of individual pixels rather than a smooth
# blur, and outlines each physical 32x16 panel's seam. Toggle either off for
# a cleaner/more solid-looking fill on a lower-resolution projector.
SECONDARY_CANVAS_SHOW_PIXEL_GRID = True
SECONDARY_CANVAS_PIXEL_GAP_PX = 2
SECONDARY_CANVAS_SHOW_PANEL_SEAMS = True

# DMX lightning FX (drivers/lighting_engine.py): kill all uplights instantly,
# then 1-3 fast strobe flashes, then fade fixture-index-2's UV channel
# (the first Rockville MINIRF4 uplighter -- the only fixture type in this
# rig with a UV channel at all; dmx_driver.py's actual Fixture 1 is a plain
# RGB win/loss indicator lamp with no UV channel) from 0 to 255.
WESTMINSTER_STROBE_MIN = 1
WESTMINSTER_STROBE_MAX = 3
WESTMINSTER_STROBE_INTERVAL_SECONDS = 0.1
WESTMINSTER_UV_RAMP_SECONDS = 2.0

# Audio routing: both DJ deck channel faders duck to 0, the chime plays,
# then faders restore to their pre-mute level. Skipped entirely (visual/DMX
# only) if Auto Voice (state.auto_announce_enabled) is OFF.
WESTMINSTER_AUDIO_DUCK_SECONDS = 0.25
WESTMINSTER_AUDIO_RESTORE_SECONDS = 0.5
# A folder, not a single file: audio/HourClockBell/ holds multiple bell
# samples (Hour1.wav, Hour2.wav, ...) and audio_engine.pick_random_chime()
# picks one at random each time the chime fires.
HOUR_CLOCK_BELL_DIR = resource_path("audio", "HourClockBell")

# ==========================================
# STANDALONE SOUND-EFFECTS ENGINE (2026-09-20) -- plays short .wav clips
# through a SEPARATE physical amplifier from the DJ music path. See
# drivers/sfx_engine.py's module docstring for why this can't just reuse
# pygame.mixer (audio/audio_engine.py's SFX chokepoint).
# ==========================================
# "USB Audio Device" (C-Media USB DAC) -- confirmed present but otherwise
# unused for output via `aplay -l` on the show Pi 2026-09-20.
#
# Addressed by ALSA card NAME ("Device", the id ALSA assigns this chip --
# see /proc/asound/cards), NOT numeric index. 2026-09-21 cold boot proved
# indices aren't stable: the USB DAC and the HiFiBerry HAT swapped slots
# (USB went from card 3 to card 2, HiFiBerry took card 3), so this
# constant's old hardcoded `3` pointed the SFX engine's EXCLUSIVE plughw
# open at the HiFiBerry HAT instead -- the startup clip played out of the
# wrong amp AND, because that grabbed the same card pygame.mixer's main
# audio needs at the exact moment main.py starts, PipeWire's stream to the
# HiFiBerry got stuck in "init" for the entire session (main show audio
# silent throughout, confirmed live via `wpctl status`). Card names come
# from the kernel driver/udev, not boot-time USB enumeration order, so
# they don't drift the way indices do -- re-run `aplay -l` (or `cat
# /proc/asound/cards`) on the Pi and update this only if the card's own
# name ever changes (e.g. the USB DAC gets physically swapped for a
# different model).
#
# drivers/sfx_engine.py targets this via plain `plughw` (exclusive access,
# confirmed working 2026-09-20) rather than ALSA's `dmix` -- dmix would let
# two clips overlap/mix instead of the second failing with "Device or
# resource busy", but this system has no ~/.asoundrc defining a named dmix
# PCM, and `dmix:CARD=n,DEV=n`/`dmix:n,n` shorthand isn't accepted without
# one (confirmed live). Not worth adding that system config for a single
# sequential startup-sound loop, which never overlaps itself -- revisit if
# a future SFX trigger genuinely needs to play concurrently with another.
SFX_ALSA_CARD_NAME = "Device"
# 2026-12-10: the USB card was taken offline. False = every sound that used
# it (startup sound, buzzer/ding/coin/win, Simon tones, countdown siren) plays
# on the MAIN speakers instead. Set True again if the USB card goes back in.
SFX_AUX_CARD_ENABLED = False
SFX_STARTUP_MAIN_VOLUME = 0.30  # startup sound level on the main speakers (0-1.0)
SFX_STARTUP_SOUND = resource_path("audio", "sound_effects", "startup.wav")
SFX_STARTUP_VOLUME = 0.10   # startup sound level relative to how loud it always played (1.0 = unchanged)
SFX_STARTUP_HW_STEP = "14"  # card hardware step it plays at (0-37; this was the card's original setting, -23 dB)

# ==========================================
# TRIVIA NIGHT SHOW FLOW (2026-08-13): Setup -> Countdown -> scripted open
# -> live show -> scripted close. See drivers/show_engine.py.
# ==========================================
TRIVIA_NIGHT_MUSIC_DIR = resource_path("audio", "TriviaNightMusic")
SHOW_INTRO_MUSIC_PATH = resource_path("audio", "gameMusic", "introTheme.wav")
SHOW_END_MUSIC_PATH = os.path.join(TRIVIA_NIGHT_MUSIC_DIR, "ShowEnd.mp3")

# Planning-tool estimate only (Setup page's "~N rounds" readout) -- average
# real-world round length (gameplay only, not counting the intermission
# that follows it, which is added separately from the operator's own
# Intermission setting). Nothing else in the codebase depends on this; it's
# a rough per-night estimate, not a timer that drives actual gameplay pacing.
SHOW_AVG_ROUND_MINUTES = 10.0

# Setup page's contracted-time range slider: both handles snap to this many
# minutes, and the whole picker spans this many hours forward from "now".
SHOW_TIME_SLIDER_STEP_MINUTES = 30
SHOW_TIME_SLIDER_MAX_HOURS_AHEAD = 5.0

# Show open (2026-10-14 rewrite), choreographed against audio/gameMusic/
# introTheme.wav (~24s). Every time below is seconds from the instant
# drivers/show_engine.py::begin_intro() starts the clip; the four rigs read
# them off state.show_phase_started_at independently:
#   LED panels 1+2 : pixels assemble into "Get Ready!", slide to "It's trivia
#                    time!", hard-cut "Let's Play" at 9s; panel 3 "Trivia"
#                    (flush right) 9.5s, panel 4 "cade" (flush left) 10.4s;
#                    held while the host talks; "spin the wheel" once the
#                    show moves on (if the playlist opens with a spin).
#   Marquee lamps  : white movie chase, off at 9s, white twinkle ramping up
#                    10-14s, fading out from 15s, then the wheel spin.
#   Outline strip  : dark, WLED "Puddles" fading up 10-14s, fade out at 15s,
#                    then steady white at 60%.
#   DMX uplights   : white chase the whole time.
#   Panels 3-6     : the decade wheel (60s/70s/80s/90s) spins for one pass of
#                    wheelTheme.wav, lands on the next song's decade, blinks
#                    through the decade stab (drivers/show_engine.py).
SHOW_INTRO_ASSEMBLE_SECONDS = 2.0        # 0 -> 2s: pixels fly together into the first line
SHOW_INTRO_LINE2_AT_SECONDS = 5.0        # "Get Ready!" slides out, "It's trivia time!" slides in
SHOW_INTRO_LINE2_OUT_AT_SECONDS = 8.0    # "It's trivia time!" slides out
SHOW_INTRO_LETS_PLAY_AT_SECONDS = 9.0    # hard cut-in; marquee lamps go out on the same beat
SHOW_INTRO_TRIVIA_AT_SECONDS = 9.5       # panel 3, flush right
SHOW_INTRO_CADE_AT_SECONDS = 10.4        # panel 4, flush left
# Show-open marquee chase (first SHOW_INTRO_LETS_PLAY_AT_SECONDS): ONE movie-marquee chase running
# clockwise around the OUTSIDE of the outermost panels only (title top + both sides, the outer side of
# panels 3/4, the outer + bottom edges of panels 5/6); every inner/seam bulb stays dark.
SHOW_INTRO_SWEEPER_MAX_SECONDS = 2.0     # a sweeper on each intro wipe-out plays at most this long...
SHOW_INTRO_SWEEPER_FADE_SECONDS = 0.3    # ...fading out over the last bit of it if it is longer
# Song changes play sweeper -> announcement -> a second sweeper as the GET READY banner clears and the
# first question wipes in (show_engine._reveal_sweeper). Off 2026-12-02 (operator: "heavy-handed");
# True brings the second one back.
SHOW_REVEAL_SWEEPER_ENABLED = False
SHOW_WHEEL_EASE_POWER = 4.0              # wheel spin ease-out: 3 = old, higher = faster start, longer crawl at the end
SHOW_INTRO_CHASE_SPACING = 4             # a lit bulb every ~4th bulb around the ring
SHOW_INTRO_CHASE_STEP_SECONDS = 0.09     # time per 1-bulb shift of the whole ring
SHOW_INTRO_TWINKLE_START_SECONDS = 10.0  # marquee twinkle + outline puddles begin their ramp (and the DMX goes steady white)
SHOW_INTRO_DMX_WHITE_LEVEL = 255         # DMX steady white through the open (2026-12-14; was a rapid white chase)
SHOW_PRACTICE_DMX_YELLOW = (255, 150, 0, 120)   # DMX solid yellow for the Pac-Man practice round (r, g, b, amber)
SHOW_INTRO_TWINKLE_FULL_SECONDS = 14.0   # ...and reach full brightness
SHOW_INTRO_TWINKLE_SPEED = 0.75          # twinkle roll rate relative to the normal 100%
SHOW_INTRO_FADE_OUT_AT_SECONDS = 15.0    # twinkle + puddles fade out
SHOW_INTRO_FADE_OUT_SECONDS = 1.0
SHOW_INTRO_WHITE_FADE_UP_SECONDS = 1.5   # outline: black -> steady white after the puddles are gone
SHOW_INTRO_WHITE_BRIGHTNESS = 0.60       # outline steady-white level (of full)
SHOW_INTRO_WHEEL_TURNS = 2                # whole extra revolutions of the pointer before it settles
SHOW_INTRO_WHEEL_BLINK_PERIOD_SECONDS = 0.4
SHOW_INTRO_WHEEL_DECADES = ["1960s", "1970s", "1980s", "1990s"]  # panels 3, 4, 5, 6 in that order
# ...the default four. Since 2026-10-27 the wheel can land on any decade: a spin
# outside these slides the four-decade window to it (50s -> 50s-80s, 2000s ->
# 70s-2000s), see drivers/intro_wheel.py::wheel_decades().
SHOW_INTRO_SLIDE_SECONDS = 0.4
# How-to-play screens (2026-12-13, operator's Vegas edit of introTheme.wav -- the song is the old one, 1 dB
# down from 15 s, 12 s longer). The operator's whole-second marks, each snapped to the song's beat
# (~127 BPM, a beat every 0.4716 s). "Let's Play / Trivia / cade" holds until the first one.
SHOW_INTRO_HOW_TO_AT_SECONDS = 26.78     # top "HOW TO PLAY" (underlined); panels 3-4 "SCAN" "QR" flashing
SHOW_INTRO_SPEED_AT_SECONDS = 38.10      # top "SPEED PAYS"
SHOW_INTRO_ALL_WIN_AT_SECONDS = 45.17    # top "ALL WIN?"; "WE" p3, "ALL" p4, "TOAST" p6 pop on a beat apart
SHOW_INTRO_TOAST_AT_SECONDS = 49.89      # same words: 4 bell dings a beat apart + the green light
SHOW_INTRO_ALL_WRONG_AT_SECONDS = 53.19  # top "ALL WRONG?"; "ANGRY" p3, "DUCK!" p6, the angry duck on 4 + 5
SHOW_INTRO_HONK_AFTER_SECONDS = 4.5      # ...and the duck-call honk this long after ALL WRONG
# The red strobe is on for the whole ALL WRONG screen (until GAME 1).
SHOW_INTRO_GAME_AT_SECONDS = 59.79       # top "GAME 1:" / "5 ROUNDS" on two lines (the night's game, its rounds)
SHOW_INTRO_GOAL_AT_SECONDS = 64.04       # "GOAL" p3, "1000" p4 (the first round's goal)
SHOW_INTRO_BEAT_SECONDS = 0.4716
SHOW_INTRO_BELLS = 4
# Once GOAL is up the song plays out to its own end (80.5 s), then the practice round starts -- hands-off
# boots too (2026-12-13, operator: "let the intro song complete"). A press before GOAL still moves on
# straight away; a press after it changes nothing (the show is already heading to the end of the song).
SHOW_INTRO_AUTO_ADVANCE_SECONDS = SHOW_INTRO_GOAL_AT_SECONDS

# Practice round (2026-12-03, operator): after the open's "Let's Play / Trivia / cade" slides away, one
# non-scored question gets the room used to their phones. drivers/show_engine.py runs it when the show's
# "practice" option is on (default on, also for shows saved before it existed). Panels: "PRACTICE!" on
# the top strip, then the question in the normal trivia layout; phones say it doesn't count.
PRACTICE_MUSIC_PATH = resource_path("audio", "gameMusic", "pacManFever.wav")
PRACTICE_QUESTION_AT_SECONDS = 5.0       # from the music's start
PRACTICE_QUESTION = {
    "question": "He has what fever?",
    "question_long": "He has what fever?",
    "choices": ["Hay", "Cabin", "Pac Man", "Spring"],
    "correct_index": 2,
    "category": "practice",
}
PRACTICE_MESSAGE = "This one doesn't count, but the next ones will!"
PRACTICE_PANEL_LINES = ("What", "fever?")   # the board's wording: panel 1 only, Pac-Man has panel 2
PRACTICE_MUSIC_FADE_MS = 1200            # the music fades as the show moves on to the wheel / first song
PRACTICE_DUCK_LEVEL = 0.40               # Show Remote's LOWER VOLUME: the practice song while the host talks
PRACTICE_SONG = ("Pac-Man Fever", "Buckner & Garcia")   # (title, artist) on the board while the host talks
TF_SHORT_MAX_CHARS = 20                  # a False answer's 1-2 word truth on panels 5+6 (factoid_engine)
PRACTICE_ANSWER_SECONDS = 60.0           # the practice question's answer clock (only that one) -- time to learn the phones
PRACTICE_MAX_SECONDS = 100.0             # safety: never hold the show longer than this (question at 5 s + 60 s + reveal)
# After the practice round the show waits for the host (any button / the admin page) -- presses this
# soon after it ends are taken as late practice answers and ignored (2026-12-04).
PRACTICE_HOLD_IGNORE_SECONDS = 1.5
# A night of several shows (2026-12-03): the intermission between one show's champion and the next show
NIGHT_BREAK_MINUTES = 10
SHOW_INTRO_PUDDLES_SPEED = 128           # WLED "sx" for the outline's Puddles
SHOW_INTRO_PUDDLES_PALETTE = 0           # index into ACCENT_PALETTE_NAMES; 0 = Default (the white color slot)
# Animation period fed into drivers/lighting_engine.py::_dj_theme_frame() for
# the DMX white chase (a snappier pace than a normal tap-tempo-driven chase).
SHOW_INTRO_CHASE_PERIOD_SECONDS = 0.35

# No fixed intro end-time constant -- with the host there the intro theme
# loops (SHOW_INTRO_LOOP_*) until a button press (drivers/show_engine.py::
# skip_intro()); a hands-off boot moves on after SHOW_HANDS_OFF_INTRO_SECONDS.


# How long a still-playing outro (ShowEnd.mp3 + applause) fades out if
# "Start Game"/schedule_start() re-enters "dark" before that outro ever
# got the chance to finish on its own (2026-08-20 fix) -- "dark" is
# supposed to be a deliberate SILENT pause, which a leftover outro track
# still audibly playing underneath it defeats entirely. Quick, not
# instant -- an abrupt hard cut reads as a glitch, same reasoning as the
# intro handoff fade above.
SHOW_DARK_ENTRY_FADE_MS = 600

# Show-close script: fade whatever's on the deck, play SHOW_END_MUSIC_PATH
# + a random applause clip together, LED champion banner, DMX twinkle for
# the song's duration, then blackout + a persistent contact-info banner
# until the next "Start Game".
SHOW_OUTRO_DECK_FADE_SECONDS = 2.0
SHOW_END_LED_CONTACT_TEXT = "DJ MARK TRIVIA 740-396-8036"
# DMX fade-to-black once ShowEnd.mp3 finishes (a smooth fade, unlike the
# intro's hard-cut flashes -- "when song stops, fade out DMX").
SHOW_OUTRO_DMX_FADE_SECONDS = 2.5

# ==========================================
# PANEL SHOW MAKER + SAVED SHOWS (2026-10-17, docs/panel_show_maker_design.md)
# drivers/panel_menu.py (boot pages on the LED panels + arcade buttons),
# drivers/show_library.py (shows.json), drivers/show_runner.py (playback/recording),
# drivers/show_bed.py (intro/wheel/stab music), web/static/designer.html.
# ==========================================
MENU_NETWORK_WAIT_SECONDS = 30.0      # network page moves on after this even if not all good
MENU_HANDS_OFF_SECONDS = 90.0         # untouched since boot -> run the last played show
SHOW_FIRST_SONG_BLACK_MAX_SECONDS = 15.0  # show goes live -> panels black until the first song wipes in (cap)
MENU_LONG_PRESS_SECONDS = 1.0         # acts on release
MENU_BLINK_PERIOD_SECONDS = 0.8       # one on+off cycle of SAVED AS / NETWORK STILL DOWN
MENU_SAVED_BLINKS = 4
MENU_NETWORK_DOWN_BLINKS = 2
# Outline strip colour while a menu button is held (drivers/accent_engine.py).
MENU_OUTLINE_COLORS = {"green": (0, 255, 0), "red": (255, 0, 0), "yellow": (255, 170, 0), "blue": (0, 0, 255)}

# Intro theme loop (Mark, 2026-10-17 -- hard-coded for now): from the loop-in
# point it repeats loop-in -> loop-out, ducked under the host, until the show
# moves on; then it swells back to full fast and fades out under what follows.
SHOW_INTRO_LOOP_IN_SECONDS = 15.549
# 2026-12-13: the longer song plays straight through to its end (80.5 s) and the practice round follows
# it, so it never needs to loop. (Was 41.875.)
SHOW_INTRO_LOOP_OUT_SECONDS = 999.0
# Duck (Mark, 2026-10-18: 40% was too quiet): to 60%, starting 2 s after the
# loop-in point, as a slow 3 s fade.
SHOW_INTRO_DUCK_LEVEL = 0.60
SHOW_INTRO_DUCK_DELAY_SECONDS = 2.0
SHOW_INTRO_DUCK_RAMP_SECONDS = 3.0
SHOW_INTRO_SWELL_SECONDS = 0.3
SHOW_INTRO_RELEASE_FADE_SECONDS = 1.0
SHOW_HANDS_OFF_INTRO_SECONDS = SHOW_INTRO_AUTO_ADVANCE_SECONDS   # hands-off boot: the whole how-to-play, then on (was 10 s)
SHOW_WHEEL_THEME_PATH = resource_path("audio", "gameMusic", "wheelTheme.wav")
SHOW_LETS_PLAY_STAB_PATH = resource_path("audio", "gameMusic", "LetsPlayStab.wav")
SHOW_STAB_LEAD_SECONDS = 1.0          # the next song starts this long before a stab ends
SHOW_SONG_DOVETAIL_FADE_SECONDS = 0.5 # that song's fade-in
SHOW_SPIN_DECK_FADE_SECONDS = 1.5     # mid-show spin: the playing song fades out first
SHOW_WHEEL_MIN_SPIN_SECONDS = 3.0     # wheel spins for one pass of wheelTheme, at least this long
SHOW_WHEEL_EXTRA_SECONDS = 0.0        # ...plus this. Tried 1.0 on 2026-10-27: the theme audibly looped; the spin must end with the music

# After the outro: the rig keeps playing easy-listening background music
# (energy_rank <= this); a panel press starts an on-the-fly encore with the
# energy back up (energy_rank >= SHOW_ENCORE_ENERGY_MIN for its first song).
SHOW_BACKGROUND_ENERGY_MAX = 2
SHOW_BACKGROUND_VOLUME_PCT = 60
SHOW_ENCORE_ENERGY_MIN = 4

# Auto-start (unattended) show = jukebox until trivia is opted into (see
# state.questions_suppressed): how long the red-button "TRIVIA QUESTION?"
# YES/NO confirm waits before cancelling itself.
JUKEBOX_TRIVIA_CONFIRM_TIMEOUT_SECONDS = 10.0

# ==========================================
# DANCE MEDLEY MODE (drivers/medley_engine.py, 2026-09-30)
# ==========================================
# A "medley machine": chains ~15s hooks (chorus/drop) of floor-filler tracks,
# beat-matched and crossfaded, then hands back to normal Auto-DJ once the
# mixable tracks are used up. Started by a LONG press of the yellow arcade
# button or the yellow "DANCE MEDLEY" button at the top of the web remote.
MEDLEY_ANALYSIS_FILE = "medley_analysis.json"      # built by tools/analyze_medley.py
MEDLEY_CANDIDATES_FILE = "medley_candidates.json"  # optional {"include": [...], "exclude": [...]} (file names or track keys)
MEDLEY_MIN_GRID_CONF = 15.0     # beat-grid confidence needed (live/organic tracks score low)
MEDLEY_MIN_ENERGY = 4           # metadata energy_rank (1-5 floor-filler scale) needed
MEDLEY_EXCLUDE_GENRES = ("Country", "Children's")  # never medley material, whatever their energy tag
MEDLEY_TEMPO_MIN = 96.0         # playable tempo window (double/half time counted)
MEDLEY_TEMPO_MAX = 140.0
MEDLEY_MAX_STRETCH = 0.04       # max speed change (pitch shift) applied to any track
MEDLEY_MAX_TEMPO_DRIFT = 0.015  # max tempo change between consecutive hooks
MEDLEY_MAX_JUMP = 0.06          # native tempo must be within this of the running tempo
# Outline speed/brightness carry over between songs; a song that saved neither
# and inherits a dial above HOT_PCT gets these calm values instead (percent).
ACCENT_COLOR_MIN_DISTANCE = 90   # outline Fx/Bg colors closer than this (sum of RGB differences) get Bg forced to black/white
ACCENT_CARRYOVER_HOT_PCT = 65
ACCENT_CARRYOVER_SPEED_PCT = 50
ACCENT_CARRYOVER_BRIGHTNESS_PCT = 35
MEDLEY_OPTIONS_FILE = "medley_options.json"  # {"source": latest|green|yellow, "songs": n} -- the remote's medley radio buttons
FF_MIN_CLIPS = 8                # a Fastest Finger round plays at least this many clips (2026-12-12)
MEDLEY_DEFAULT_SONGS = 10       # song count when nothing is saved (length is set by the song count; MEDLEY_MAX_SECONDS below is off)
MEDLEY_SOURCES = ("latest", "green", "yellow")  # latest edited clips first | human-edited only | AI-included only
MEDLEY_MIN_TRACKS = 4           # fewer mixable tracks than this = no medley
MEDLEY_MAX_TRACKS = 60
MEDLEY_MAX_SECONDS = 0          # optional hard cap on medley length in seconds, 0 = none (operator, 2026-10-01: length is controlled by the song count; was 180)
MEDLEY_HOOK_TARGET_SECONDS = 15.0  # aim for this hook length (even bar counts; never over the analyzed window)
MEDLEY_EXTRA_BARS = 3             # bars added to every hook so the exit isn't early (operator, 2026-09-30)
MEDLEY_MAX_HOOK_SECONDS = 29.0    # hard ceiling on any hook, extra bars included
MEDLEY_HOOK_OVERRIDES_FILE = "medley_hook_overrides.json"  # per-song {"start_beats": n, "end_beats": n}, written when you press RESUME in the remote's EDIT TRANSITION
MEDLEY_MIN_HOOK_BEATS = 8
MEDLEY_EDIT_LEAD_SECONDS = 8.0   # transition editor: after an End tweak, replay from this long before the exit
MEDLEY_EDIT_POST_SECONDS = 6.0   # ...and stop this long into the next hook
MEDLEY_XFADE_BEATS = 1
MEDLEY_REVEAL_SECONDS = 3.0       # game: how long the previous statement's answer shows on the LEDs / phones
MEDLEY_LISTEN_SECONDS = 2.0       # game: TRUE/FALSE stay locked this long into each hook (and through the
                                  # previous answer's reveal) so a blind instant tap can't win fastest finger
MEDLEY_RESULTS_SECONDS = 15.0    # game: end-of-medley leaderboard on the main screen
MEDLEY_BANNER_SCROLL_PX_PER_SEC = 20.0  # "MEDLEY TIME!" on panels 3+4: scroll speed
MEDLEY_BANNER_BOB_PX = 3               # ...and how far it bobs up/down
MEDLEY_BANNER_BOB_PERIOD_SECONDS = 1.6

# Star-filter flares on the practice TV board (graphics/rig_view.py, 2026-11-18): a soft bloom
# plus four thin spikes, over MARQUEE BULBS only (never the outline strip, never the LED panels).
# Mark's rules: flares ride the moving edge of exactly three things and appear nowhere else
# (no random twinkles, nothing during song play-outs):
#   "wipe"  - the white band of the "get ready" wipe and the song-change wipes
#   "sheen" - the shimmer sweeping the lit answer panels while a question is open
#   "chase" - the correct-answer chase, on the answer bulbs only (not the top title strip)
# The show app says which one is running (graphics/rig_feed.py); with no signal there are no flares.
# Edge flares turn slightly as they fade.
RIG_FLARES_ENABLED = True
RIG_FLARES_LENGTH = 9.0                 # spike half-length, in bulb radii
RIG_FLARES_MIN_BRIGHT = 150             # a bulb must be at least this bright (0-255) to keep its flare
RIG_FLARES_EDGE_JUMP = 100              # a bulb this much brighter in one frame is "on the edge"...
RIG_FLARES_EDGE_WHITE_JUMP = 60         # ...or this much whiter (the white edge / sheen)
RIG_FLARES_INTRO_MAX = 12               # show-open chase: star flares on the moving chase bulbs at once
RIG_FLARES_EDGE_MAX = 6                 # sheen / chase edge flares at once
RIG_FLARES_WIPE_MAX = 36                # wipe flares at once (the strongest moment: "next song!")
RIG_FLARES_WIPE_DENSITY = 1.0           # share of the bulbs in a wipe's band that flare
RIG_FLARES_WIPE_LENGTH = 13.0           # wipe flare spike half-length, in bulb radii (bigger than the others)
RIG_FLARES_WIPE_LIFE_SECONDS = (0.18, 0.3)  # born full strength on the edge, gone almost at once: they travel with it
RIG_FLARES_WIPE_ANGLE = 35.0            # degrees an edge flare turns over its life

# HOOK WORDS (drivers/hook_words.py, 2026-10-11): a song's signature phrase
# across panels 3-6, one word per panel, each appearing as it's sung.
HOOK_WORDS_ENABLED = True
HOOK_WORDS_FILE = resource_path("hook_words.json")
HOOK_WORDS_LEAD_SECONDS = 0.10        # show each word this much early (audio output + LED pipeline delay)
HOOK_WORDS_CLEAR_BEFORE_SECONDS = 0.6 # panels 3-6 go dark this long before the first word
HOOK_WORDS_HOLD_SECONDS = 2.5         # the full phrase holds this long after the last word appears
HOOK_WORDS_POP_SECONDS = 0.15         # each word flashes inverted (lit box, dark letters) as it lands
HOOK_WORDS_DEMO_LEAD_IN_SECONDS = 9.0 # demo button: jump to this long before the phrase
MEDLEY_ENTRY_FADE_SECONDS = 1.5   # fade from the normal track into the first hook
MEDLEY_LAST_TAIL_SECONDS = 4.0    # the last hook rings out this long
MEDLEY_HANDOFF_LEAD_SECONDS = 6.0 # start the normal-track crossfade this early (its decode takes a moment)
MEDLEY_TARGET_RMS = 0.27          # per-hook level matching target (linear RMS, ~ -11 dBFS)
MEDLEY_LONG_PRESS_SECONDS = 1.0   # yellow button hold to start/stop a medley
# Announcements are always off in a medley. Sweepers: "off" | "medley" (only
# audio/MedleySweepers) | "all" (also the regular audio/sweepers folder).
MEDLEY_SWEEPER_DIR = resource_path("audio", "MedleySweepers")
MEDLEY_SWEEPER_MODE_DEFAULT = "medley"
MEDLEY_SWEEPER_EVERY = 1          # a sweeper every Nth hook change (1 = every one, 2026-10-06)
# Each medley hook change also runs a light transition (marquee + matrix),
# paired with that sweeper's class like a normal song change
# (SWEEPER_TRANSITION_STYLES) but with no dark hold: clear, then reveal.
# Vocal-drop ending (2026-10-03 demo): if the last song has a precomputed
# instrumental (audio/MedleyStems/<song file name minus .mp3>.inst.flac, made
# offline with Demucs), the medley doesn't fade at its out point -- the vocals
# drop (1-beat crossfade to the instrumental) and the song carries on as a bed
# for the host's "fastest finger" review: a sweeper fires and the bed ducks a
# few bars later (live deck-volume duck), the winner screen goes up, and the
# bed fades after MEDLEY_DROP_BED_SECONDS. The winner screen then HOLDS until
# ANY panel button, which crossfades back into normal play.
MEDLEY_STEMS_DIR = resource_path("audio", "MedleyStems")
MEDLEY_VOCAL_DROP = True
MEDLEY_DROP_PREFER_LAST = True    # pick a song that has an instrumental as the final hook when one fits
MEDLEY_DROP_BED_SECONDS = 75.0    # longest bed after the drop (less if the song ends sooner)
MEDLEY_DROP_SWEEPER_BARS = 2      # sweeper + duck this many bars after the drop
MEDLEY_DROP_DUCK_DB = -5.0        # live duck of the bed under the host
MEDLEY_DROP_DUCK_RAMP_SECONDS = 0.6   # live deck-volume ramp, fired with the sweeper
MEDLEY_DROP_FADE_SECONDS = 5.0    # bed fade-out at its end
FF_BED_AUTO_END_SECONDS = 10.0
# Fastest Finger's song pool (2026-11-26): much wider than Dance Medley's (MEDLEY_* below/above), since
# it's guessing the artist, not keeping a dance floor. Anything not set here uses the MEDLEY_ value.
FF_POOL_MIN_ENERGY = 2            # medley: 4 (floor-fillers only)
FF_POOL_ALLOW_UNTAGGED = True     # songs with no energy tag yet are in too (slow dances still out)
FF_POOL_MIN_GRID_CONF = 5.0       # medley: 15 -- live/organic recordings are welcome
FF_POOL_EXCLUDE_GENRES = ("Children's",)   # medley also leaves out Country
FF_POOL_TEMPO_MIN = 80.0          # medley: 96-140 (double/half time counted)
FF_POOL_TEMPO_MAX = 165.0
FF_POOL_MAX_STRETCH = 0.05        # medley: 0.04 -- max speed change on any clip
FF_POOL_MAX_TEMPO_DRIFT = 0.04    # medley: 0.015 -- tempo change from one clip to the next
FF_POOL_MAX_JUMP = 0.10           # medley: 0.06    # Fastest Finger round: the bed/winner screen moves on by itself after this (0 = wait for a button)

# Manual recovery button (drivers/recovery_button.py): a momentary switch
# between GPIO4 (physical pin 7) and GND (pin 6 or 9), internal pull-up,
# active LOW -- same wiring shape as the Simon buttons. Pressing it resets the
# marquee ESP32's serial link and kicks off a Bluetooth gamepad reconnect.
# Harmless while nothing is wired (the pull-up reads "not pressed").
RECOVERY_BUTTON_ENABLED = True
RECOVERY_BUTTON_PIN = 4
RECOVERY_BUTTON_COOLDOWN_SECONDS = 5.0

# Physical shutdown button (drivers/shutdown_button.py, 2026-10-07): momentary
# switch between GPIO26 (physical pin 37) and GND (physical pin 39), internal
# pull-up, active LOW. Held HOLD_SECONDS -> instant blackout (lights, matrix,
# sound), then after DARK_SECONDS the same graceful teardown + Pi poweroff as
# the web remote's SHUT DOWN PI.
SHUTDOWN_BUTTON_ENABLED = True
# 2026-10-28: swapped with the blackout button -- the kill switch is now the
# button on GPIO16 (physical pin 36, GND pin 34).
SHUTDOWN_BUTTON_PIN = 16
# 2.0 (was 1.0) since 2026-10-08: the pin sees phantom ~0.8-0.9s LOW pulses
# (logged during startup), uncomfortably close to a 1s hold.
SHUTDOWN_BUTTON_HOLD_SECONDS = 2.0
SHUTDOWN_BUTTON_DARK_SECONDS = 0.5
# 2026-10-07: false shutdowns ~25s into the boot load (3x in a row), so the
# button is ignored for the first 90s after the app starts; it must also read
# released once after that before a press counts.
SHUTDOWN_BUTTON_STARTUP_IGNORE_SECONDS = 30.0  # was 90 until 2026-10-28 (pull-up + cap fixed the phantom presses)

# Physical blackout button (drivers/blackout_button.py, 2026-10-28): momentary
# switch between GPIO16 (physical pin 36) and GND (physical pin 34), internal
# pull-up, active LOW. Each press toggles the admin blackout (same as the web
# remote's BLACKOUT). PRESS_SECONDS of solid LOW counts as a press (noise
# filter); COOLDOWN stops contact bounce double-toggling.
BLACKOUT_BUTTON_ENABLED = True
# 2026-10-28: swapped with the kill switch -- blackout is now the closer
# button on GPIO26 (physical pin 37, GND pin 39).
BLACKOUT_BUTTON_PIN = 26
BLACKOUT_BUTTON_PRESS_SECONDS = 0.08
BLACKOUT_BUTTON_COOLDOWN_SECONDS = 0.5
BLACKOUT_BUTTON_STARTUP_IGNORE_SECONDS = 5.0
# BCM -> physical header pin, for log messages.
GPIO_PHYSICAL_PIN = {4: 7, 16: 36, 24: 18, 25: 22, 26: 37}
# Backup for the GPIO26 kill switch (2026-10-24): holding the green AND blue
# arcade buttons together this long, in any mode/phase, runs the same blackout
# + graceful poweroff (simon_engine.poll_hardware -> shutdown_button.request).
SHUTDOWN_PANEL_COMBO_COLORS = ("green", "blue")
SHUTDOWN_PANEL_COMBO_HOLD_SECONDS = 5.0

# Bluetooth gamepad reconnect feedback (drivers/bluetooth_engine.py::
# reconnect_paired_devices_async(), drivers/recovery_button.py): how long its
# CONNECTING/SUCCESS/NO GAMEPAD text is held once the attempt resolves.
GAMEPAD_CONNECT_FEEDBACK_HOLD_SECONDS = 3.0
# Safety ceiling for the "CONNECTING..." message shown the instant blue is
# pressed, before the background reconnect attempt (which can itself take
# up to _LIST_TIMEOUT_S + _CONNECT_TIMEOUT_S per paired device, drivers/
# bluetooth_engine.py) has resolved -- so a wedged/never-returning attempt
# can't leave "CONNECTING..." on the panels forever. reconnect_paired_
# devices_async() overwrites this with a fresh GAMEPAD_CONNECT_FEEDBACK_
# HOLD_SECONDS window the moment it actually finishes, whichever comes first.
GAMEPAD_CONNECT_PENDING_MAX_SECONDS = 15.0

# ==========================================
# BITMAP PIXEL FONT ENGINE (5x7 Grid)
# ==========================================
FONT_5X7 = {
    'A': ["01110","10001","10001","11111","10001","10001","10001"],
    'B': ["11110","10001","10001","11110","10001","10001","11110"],
    'C': ["01111","10000","10000","10000","10000","10000","01111"],
    'D': ["11110","10001","10001","10001","10001","10001","11110"],
    'E': ["11111","10000","10000","11110","10000","10000","11111"],
    'F': ["11111","10000","10000","11110","10000","10000","10000"],
    'G': ["01111","10000","10000","10011","10001","10001","01110"],
    'H': ["10001","10001","10001","11111","10001","10001","10001"],
    'I': ["01110","00100","00100","00100","00100","00100","01110"],
    'J': ["00001","00001","00001","00001","00001","10001","01110"],
    'K': ["10001","10010","10100","11000","10100","10010","10001"],
    'L': ["10000","10000","10000","10000","10000","10000","11111"],
    'M': ["10001","11011","10101","10001","10001","10001","10001"],
    'N': ["10001","11001","10101","10011","10001","10001","10001"],
    'O': ["01110","10001","10001","10001","10001","10001","01110"],
    'P': ["11110","10001","10001","11110","10000","10000","10000"],
    'Q': ["01110","10001","10001","10001","10101","10010","01101"],
    'R': ["11110","10001","10001","11110","10100","10010","10001"],
    'S': ["01111","10000","10000","01110","00001","00001","11110"],
    'T': ["11111","00100","00100","00100","00100","00100","00100"],
    'U': ["10001","10001","10001","10001","10001","10001","01110"],
    'V': ["10001","10001","10001","10001","10001","01010","00100"],
    'W': ["10001","10001","10001","10001","10101","11011","10001"],
    'X': ["10001","10001","01010","00100","01010","10001","10001"],
    'Y': ["10001","10001","01010","00100","00100","00100","00100"],
    'Z': ["11111","00001","00010","00100","01000","10000","11111"],

    # Lowercase -- narrower than uppercase where the letterform allows it
    # (i/j/l/f/k/r/t), which is the main lever for condensing pixel usage
    # since most real-world display text (track titles, factoids) is
    # naturally mixed/lower case rather than shouted uppercase.
    'a': ["00000","00000","01110","00001","01111","10001","01111"],
    'b': ["10000","10000","11110","10001","10001","10001","11110"],
    'c': ["00000","00000","01111","10000","10000","10000","01111"],
    'd': ["00001","00001","01111","10001","10001","10001","01111"],
    'e': ["00000","00000","01110","10001","11111","10000","01111"],
    'f': ["0011","0100","1110","0100","0100","0100","0100"],
    'g': ["00000","00000","01111","10001","10001","01111","00001"],
    'h': ["10000","10000","11110","10001","10001","10001","10001"],
    'i': ["01","00","01","01","01","01","01"],
    'j': ["001","000","001","001","001","101","011"],
    'k': ["1000","1000","1010","1100","1010","1010","1001"],
    'l': ["10","10","10","10","10","10","11"],
    'm': ["00000","00000","11010","10101","10101","10101","10101"],
    'n': ["00000","00000","10110","11001","10001","10001","10001"],
    'o': ["00000","00000","01110","10001","10001","10001","01110"],
    'p': ["00000","00000","11110","10001","10001","11110","10000"],
    'q': ["00000","00000","01111","10001","10001","01111","00001"],
    'r': ["0000","0000","1011","1100","1000","1000","1000"],
    's': ["00000","00000","01111","10000","01110","00001","11110"],
    't': ["0100","0100","1111","0100","0100","0100","0011"],
    'u': ["00000","00000","10001","10001","10001","10001","01111"],
    'v': ["00000","00000","10001","10001","10001","01010","00100"],
    'w': ["00000","00000","10001","10001","10101","10101","01010"],
    'x': ["00000","00000","10001","01010","00100","01010","10001"],
    'y': ["00000","00000","10001","10001","01111","00001","01110"],
    'z': ["00000","00000","11111","00010","00100","01000","11111"],

    '0': ["01110","10001","10011","10101","11001","10001","01110"],
    '1': ["00100","01100","00100","00100","00100","00100","01110"],
    '2': ["01110","10001","00001","00110","01000","10000","11111"],
    '3': ["11110","00001","00001","00110","00001","00001","11110"],
    '4': ["00010","00110","01010","10010","11111","00010","00010"],
    '5': ["11111","10000","10000","11110","00001","00001","11110"],
    '6': ["01110","10000","10000","11110","10001","10001","01110"],
    '7': ["11111","00001","00010","00100","01000","01000","01000"],
    '8': ["01110","10001","10001","01110","10001","10001","01110"],
    '9': ["01110","10001","10001","01111","00001","00001","01110"],
    ':': ["00000","00100","00100","00000","00100","00100","00000"],
    '!': ["00100","00100","00100","00100","00100","00000","00100"],
    '*': ["00000","10101","01110","11111","01110","10101","00000"],
    '#': ["01010","11111","01010","01010","11111","01010","00000"],
    ' ': ["000","000","000","000","000","000","000"],  # narrow -- avoids huge whitespace gaps
    '-': ["00000","00000","00000","11111","00000","00000","00000"],
    '>': ["10000","01000","00100","00010","00100","01000","10000"],
    '<': ["00001","00010","00100","01000","00100","00010","00001"],
    '.': ["00000","00000","00000","00000","00000","01100","01100"],
    ',': ["00000","00000","00000","00000","00000","01100","01000"],
    "'": ["01100","01100","01000","00000","00000","00000","00000"],
    '?': ["01110","10001","00001","00110","00100","00000","00100"],
    '&': ["01100","10010","10100","01000","10101","10010","01101"],
    '(': ["00010","00100","01000","01000","01000","00100","00010"],
    ')': ["01000","00100","00010","00010","00010","00100","01000"],
    '/': ["00001","00010","00010","00100","01000","01000","10000"],
    '%': ["11001","11010","00010","00100","01000","01011","10011"],
}


# --- Rig status OLED + current sensor (drivers/status_display_engine.py, 2026-10-14) ---
# 128x64 I2C OLED and an INA219/INA226 on the Pi's I2C bus 1 (header pins 3/5).
# Harmlessly does nothing until the hardware + `pip install luma.oled smbus2` exist.
STATUS_DISPLAY_ENABLED = True
STATUS_DISPLAY_CONTROLLER = "ssd1306"        # or "sh1106" (common on 1.3" boards)
STATUS_DISPLAY_ADDR = 0x3C
STATUS_DISPLAY_CONTRAST = 80                 # 0-255; low = longer OLED life
STATUS_DISPLAY_SENSOR_ADDR = 0x40
STATUS_DISPLAY_SHUNT_OHMS = 0.1              # 0.1 on stock INA219 boards; match your shunt
STATUS_DISPLAY_TUNNEL_WARN_AFTER_SECONDS = 90.0
# Battery-time estimate: remaining Wh = capacity x linear(volts empty..full)
STATUS_DISPLAY_BATTERY_WH = 100.0            # PLACEHOLDER -- set to the real pack
STATUS_DISPLAY_BATTERY_EMPTY_V = 10.5        # PLACEHOLDER
STATUS_DISPLAY_BATTERY_FULL_V = 12.6         # PLACEHOLDER

# ==========================================
# PRACTICE RIG (2026-11-11)
# ==========================================
# A Pi with no game board attached (the second Pi, on an HDMI TV) rehearses
# the show: graphics/rig_view.py draws the whole board full-screen -- LED
# panels, marquee bulbs, outline strip, the four button lights -- in place of
# the dev simulator window. Switched on by a practice_rig.json next to this
# file (not in git, same idea as failover_role.json); its contents are
# optional settings: {"fps": 20, "tv_mode": "1280x720"}. The GPIO kill/blackout/recovery buttons are
# off here: nothing is wired to those pins on the practice Pi.
PRACTICE_RIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "practice_rig.json")
PRACTICE_RIG = os.path.exists(PRACTICE_RIG_PATH)
RIG_VIEW_FPS = 20            # TV frames sent per second (the show loop itself stays at 40)
RIG_VIEW_PORT = 47821        # localhost UDP: show app -> the practice-board window (graphics/rig_view.py)
RIG_VIEW_TV_MODE = ""        # e.g. "1280x720": TV mode set before the window opens ("" = leave it)
RIG_VIEW_OFF_PIXEL = 26      # red level of an unlit panel LED on the TV
if PRACTICE_RIG:
    import json as _json
    try:
        with open(PRACTICE_RIG_PATH, "r", encoding="utf-8") as _f:
            _practice = _json.load(_f) or {}
    except Exception:
        _practice = {}
    RIG_VIEW_FPS = int(_practice.get("fps", RIG_VIEW_FPS))
    RIG_VIEW_TV_MODE = str(_practice.get("tv_mode", RIG_VIEW_TV_MODE))
    SHUTDOWN_BUTTON_ENABLED = False
    BLACKOUT_BUTTON_ENABLED = False
    RECOVERY_BUTTON_ENABLED = False
    SECONDARY_CANVAS_ENABLED = False


# Self test (2026-11-23, Setup page SELF TEST; drivers/selftest_engine.py): plays every show back to back
# with no host at 0/20/40/60/80/100% linger and logs how long each run took.
SELFTEST_FILE = "selftest.json"
SELFTEST_INTRO_PAUSE_SECONDS = 10.0     # at the intro's pause (theme looping for the host), then on
SELFTEST_GAP_SECONDS = 4.0              # between closing one run and loading the next
SELFTEST_RESUME_DELAY_SECONDS = 25.0    # after an app restart mid-test, before the run starts again
SELFTEST_BOT_TEAMS = 10                 # tools/phone_bots.py teams on 127.0.0.1
SELFTEST_BOT_SKILL = 0.6                # "medium IQ"
SELFTEST_STALL_SECONDS = 720.0          # nothing moved this long = a hang (100% linger songs play out)
SELFTEST_SOLO_WAIT_SECONDS = 20.0       # a solo round waiting for the host is ended after this
SELFTEST_BED_HOLD_SECONDS = 15.0        # Fastest Finger's vocal-drop bed: the "host" talks this long
SELFTEST_MAX_RUN_SECONDS = 4 * 3600.0

# Intermission fit (2026-11-23, drivers/win_sequence_engine.py::_fit_intermission): the break's last song
# ends on the timer -- the song before it is faded early by the overrun, or the break ends early when no
# other song fits.
INTERMISSION_FIT_ENABLED = True
INTERMISSION_EARLY_END_MAX_SECONDS = 30.0   # a gap this small after a song: end the break with it
INTERMISSION_FIT_TOLERANCE_SECONDS = 5.0    # the last song may run this far past the timer
INTERMISSION_FIT_MIN_PLAY_SECONDS = 75.0    # a song faded early still plays at least this long
INTERMISSION_FIT_BIG_CUT_SECONDS = 60.0     # a fade-early bigger than this ...
INTERMISSION_EARLY_END_STRETCH_SECONDS = 45.0   # ... ends the break early instead, if that's within this
# 2026-11-24 (operator): the intermission's last song may run past the timer, but never by more than this --
# it is faded out right here and the next game starts ("over by a minute is a bit much").
INTERMISSION_MAX_OVERRUN_SECONDS = 60.0

# Show Designer playlist preview (2026-11-24): which playlist songs each round will likely use, from
# the self test (10 teams, 1000 goal). A trivia song plays until the quiz is done (~this many seconds),
# then the linger share of what's left (drivers/auto_dj_engine.py); a 1000-point trivia round takes
# ~this many points per song. "Wait, how much?" plays the playlist under its questions for ~this long.
SHOW_EST_TRIVIA_POINTS_PER_SONG = 220
SHOW_EST_TRIVIA_QUIZ_SECONDS = 85
SHOW_EST_WHM_SECONDS = 210
SHOW_EST_FF_MINUTES = 4.5
SHOW_EST_CLIFF_MINUTES = 3.3
SHOW_EST_SIMON_MINUTES = 4.0
SHOW_EST_INTRO_MINUTES = 0.5
SHOW_EST_PRACTICE_MINUTES = 1.35     # the warm-up after the intro: Pac-Man Fever plays through once (79 s)
SHOW_EST_OUTRO_MINUTES = 0.7
MEDLEY_DRY_WAIT_SECONDS = 8.0   # a medley deck that ran dry waits this long for its next clip (2026-11-23)
MEDLEY_DRY_CONFIRM_SECONDS = 0.6   # a medley deck must stay silent this long before it counts as dry


# ==========================================
# DEMO MODE (2026-12-02): the Windows laptop's "Triviacade Demo" desktop shortcut
# (tools/demo_launcher.pyw) runs a copy of the app that plays shows by itself with bot teams.
# TRIVIACADE_DEMO=1: its own public link (not triviacade.com/play, which stays on the real rig), no Show
# Designer / question / results / failover traffic, no AI.
# ==========================================
DEMO_MODE = os.environ.get("TRIVIACADE_DEMO") == "1"
if DEMO_MODE:
    # Live (2026-12-02, operator): the demo gets its own public link, and its QR codes (board, admin
    # page) point straight at it -- triviacade.com/play stays with the real rig / the Lenovo, which keep
    # re-claiming it every minute. drivers/tunnel_engine.py skips the redirector in demo mode.
    TUNNEL_REDIRECT_PLAY_URL = ""
    TUNNEL_REDIRECT_ADMIN_URL = ""
    # The intro waits for the presenter: any key on the board (graphics/rig_view.py) moves it on.
    SELFTEST_INTRO_PAUSE_SECONDS = 10 ** 9
# The demo boots into the panel menu (2026-12-08): left/right arrows = green/red, spacebar = blue (START);
# the chosen show then plays by itself with this many bot teams at this linger %.
DEMO_BOT_TEAMS = 6
DEMO_LINGER = 20
if DEMO_MODE:
    RESULTS_PUBLIC_URL = ""
    FAILOVER_ENABLED = False
    FAILOVER_URL = ""
    WEB_DESIGNER_API_URL = ""
    QUESTION_SYNC_API_URL = ""
    ANTHROPIC_API_KEY = ""
    AI_CLEANUP_ENABLED = False
    FACTOID_AI_ENABLED = False

# RESUME (2026-12-15, drivers/show_engine.py::resume_from): the show comes back on the song it was on,
# a few seconds before where it stopped -- unless that song had less than this left (then the next song).
RESUME_BACKUP_SECONDS = 3.0
RESUME_MIN_SECONDS_LEFT = 25.0
MENU_RESUME_CONFIRM_SECONDS = 20.0     # panel RESUME? confirm page goes back to LOAD by itself after this

# Host spotlight (2026-12-15, drivers/host_spot_engine.py): the Rockville uplight at DMX 145 (fixture 10)
# is the host's spotlight now -- out of every uplight look. Any gamepad button fades it up to white /
# out again (the gamepad's only job: GAMEPAD_SPOTLIGHT_ONLY retires every older gamepad function).
HOST_SPOT_ENABLED = True
HOST_SPOT_FIXTURE = 10                  # 1 + (10 - 1) * 16 = DMX 145
HOST_SPOT_RGBW = (0, 0, 0, 255)         # the MINIRF4's own white emitter only
HOST_SPOT_MAX_LEVEL = 1.0               # dimmer at full fade-up (0-1)
HOST_SPOT_FADE_UP_SECONDS = 1.0
HOST_SPOT_FADE_DOWN_SECONDS = 1.5
GAMEPAD_SPOTLIGHT_ONLY = True

# Pitch Demo (2026-12-15, drivers/pitch_demo.py): a 30-second timed show for the camera, run from /pitch.
PITCH_DEMO_BUTTON = "red"               # the one panel button armed for the slam (green / red / yellow / blue)
PITCH_DEMO_BUZZER = "buzzer.wav"        # audio/sound_effects/ -- the slam's sound
PITCH_DEMO_SONG = resource_path("audio", "gameMusic", "pitchDemo.wav")   # 132.3 BPM; the steps sit on its beats
PITCH_DEMO_SWEEP_BEATS = 2              # the colour sweep: a new colour front every this many beats
PITCH_DEMO_START_DELAY = 1.0            # standby: a panel button starts the take this long later (hand out of the shot)
# The uplights in the order the sweep crosses them (fixture numbers; the host spotlight is skipped anyway).
# Reorder to match where they stand in the room, first to last.
PITCH_DEMO_SWEEP_ORDER = [1, 2, 3, 4, 5, 6, 7, 8, 9, 11]
PITCH_DEMO_MAX_HOLD_SECONDS = 600.0     # left on the logo (or in standby) this long untouched -> back to normal


# Rotating up-light looks (2026-12-17, drivers/look_rotation.py): while a song plays, the 7 up lights
# (fixtures 1-7) change pattern AND colour theme every DMX_ROTATION_BARS bars on a downbeat; the song's
# hooks (chorus) start a bolder look. Replaces the per-song hand looks, except songs slowed to half or
# quarter tempo. Scope: "intermission" (intermission songs only) or "all" (every DJ-mode song).
DMX_ROTATION_ENABLED = True
DMX_ROTATION_SCOPE = "all"          # 2026-12-17 operator: every song, not just intermission
DMX_ROTATION_BARS = 16
