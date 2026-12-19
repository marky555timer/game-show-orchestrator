# state.py
import time
import config


# Persisted DMX hold (2026-12-11): {"enabled", "override_color", "color_index", "brightness"}
import json as _json, os as _os
DMX_HOLD_FILE = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "dmx_hold.json")
_DMX_HOLD_KEYS = {"enabled": "show_dmx_hold", "override_color": "show_dmx_hold_override_color",
                  "color_index": "show_dmx_hold_color_index", "brightness": "show_dmx_hold_brightness"}


def load_dmx_hold(st):
    try:
        with open(DMX_HOLD_FILE, encoding="utf-8") as f:
            saved = _json.load(f)
    except FileNotFoundError:
        return
    except Exception as e:
        print(f"[STATE] Could not read {DMX_HOLD_FILE}: {e}")
        return
    for key, attr in _DMX_HOLD_KEYS.items():
        if key in saved:
            setattr(st, attr, type(getattr(st, attr))(saved[key]))


def save_dmx_hold(st):
    data = {key: getattr(st, attr) for key, attr in _DMX_HOLD_KEYS.items()}
    tmp = DMX_HOLD_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(data, f)
        _os.replace(tmp, DMX_HOLD_FILE)
    except Exception as e:
        print(f"[STATE] Could not save {DMX_HOLD_FILE}: {e}")


class State:
    MODE_DJ = 0
    MODE_GAME = 1
    MODE_SPACE_INVADERS = 2
    MODE_SIMON = 3

    def __init__(self):
        self.mode = self.MODE_DJ
        self.music_volume = 50
        self.status_msg = "SYS OK"
        self.msg_timer = 0
        self.active_option = "A"
        self.active_track = "NO TRACK LOADED"
        
        # Crossfader & Deck Track Storage
        self.deck1_track = ("", "")  # no placeholder text: nothing may show before the first song
        self.deck2_track = ("", "")
        self.active_deck = 1  # 1 or 2
        self.now_playing_duration = 0.0  # exact length (sec) of the active deck's track
        self.now_playing_path = ""       # audio file path of the active deck's track
        self.now_playing_start_offset = 0.0  # seconds in the active deck's song started (Cliffhanger chorus start)
        self.now_playing_started_at = 0.0  # wall time the active deck's audio was at 0s (re-aligned on every seek)

        # True once a deck's (title, artist) came from an exact rekordbox
        # DB match or a resolved AI cleanup -- i.e. NOT a raw regex guess.
        self.deck1_confident = False
        self.deck2_confident = False

        # How a deck's confident ID was resolved -- "db" | "ai_cache" |
        # "ai_fresh" | "" -- set by drivers/rekordbox_driver.py alongside
        # deckN_confident. Feeds the mobile remote's now-playing status
        # (CACHED/FRESH/UNAVAILABLE), see web/remote_server.py.
        self.deck1_track_source = ""
        self.deck2_track_source = ""

        # AI-generated "did you know" factoid preview + AI pipeline status for
        # the currently buffered track. factoid_track_key ties this content
        # to a specific track so a deck change doesn't show stale info. This
        # mirrors track_question_queue[0] (peek only) -- it drives the DJ-mode
        # panel3 status indicator and optional top-page factoid display, and
        # is separate from the ACTIVE round question below.
        self.factoid_track_key = ""
        self.factoid_headline = ""
        self.factoid_full = ""
        self.factoid_status = ""           # human-readable reason, console only

        # The ACTIVE on-screen round question -- only populated when a
        # question is actually pulled into play (Btn6 pop, multi-question
        # auto-advance, or an offline fallback), not merely prefetched.
        self.factoid_question = ""
        self.factoid_choices = []          # list of 4 answer strings
        # Phone-length wording of the same question (LED uses the short
        # text above). factoid_long_pair = the short question these belong
        # to; /api/player/state only uses them while it still matches.
        self.factoid_question_long = ""
        self.factoid_choices_long = []
        self.factoid_long_pair = ""
        self.factoid_correct_index = -1    # index into factoid_choices
        # When the CURRENT factoid_choices became active (time.time()) --
        # drives the compressed per-option cascade build-up every Game
        # Mode question gets (2026-09-18, graphics/matrix_canvas.py +
        # drivers/wled_engine.py, via drivers/factoid_engine.py::
        # question_reveal_count()). Distinct from the Mystery Band
        # teaser's own state.mystery_started_at/longer reveal sequence.
        self.factoid_question_started_at = 0.0

        # True/False-only: the actual correct fact, populated whenever the
        # statement's correct answer is "False" so the reveal phase can show
        # the room what's actually true instead of just "FALSE". Empty for
        # every other question shape (multiple_choice, price game, etc.).
        self.factoid_correction = ""
        self.factoid_correction_short = ""   # a False answer's truth in 1-2 words (panels 5+6, big)
        # The ACTIVE question's longer story ("full"), for the host's remote (2026-11-30).
        # factoid_full is only the prefetch preview of the song's first question.
        self.factoid_info = ""
        # Category tag of the CURRENTLY active question (e.g.
        # "identify_band", "era", "true_false") -- lets grading logic key
        # off question type without depending on other state that can have
        # already moved on by grading time (e.g. state.mystery_active).
        self.factoid_category = ""

        # --- Multiplayer QR quiz (2026-08-09) ---
        # player_id -> {"initials": str, "selected_index": int, "locked": bool,
        # "score": int, "locked_at": float, "avatar_color": str}. "locked_at"
        # (2026-08-11) is the timestamp of that player's own /api/player/lock
        # call, used to find who answered first for the mystery-question
        # bonus point. "avatar_color" (2026-08-16, QUIZCADE avatar feature)
        # is one of AVATAR_COLORS below, chosen at join -- see
        # web/static/play.html's palette picker; its JS AVATAR_COLORS array
        # must stay in sync with this list (no shared config channel between
        # the backend and static HTML in this codebase).
        # Populated by web/remote_server.py's /api/player/join; empty means
        # "nobody's signed up" -- every consumer (grading, the matrix
        # scorecard) falls back to the original single-shared-answer
        # behavior in that case, so the game works identically whether zero
        # or fifty phones are connected.
        # 2026-11-15: players are TEAMS. "name" is the team name as typed (shown
        # on phones), "initials" the LED-safe ASCII/uppercase form of it (what
        # the panels draw), "emoji" the avatar picked from the phone's own
        # emoji keyboard, "streak"/"best_streak" the consecutive right answers
        # (a miss or no answer resets it), "correct"/"asked" the night's tally,
        # "last_points" what the last graded question paid them.
        self.quiz_players = {}
        # One record per graded question, for the end-of-night recap:
        # {"n", "question", "choices", "correct_index", "category", "picks": {pid: index}}
        self.quiz_history = []
        # Id of tonight's show (drivers/results_archive.py); phones keep it so a
        # finished night's results stay viewable. "" outside a show.
        self.show_session_id = ""
        # Category round in progress (drivers/category_round_engine.py), or None.
        self.category_round = None
        self.category_auto = False   # start a category round every few songs on its own
        AVATAR_COLORS = ["red", "amber", "cyan", "green", "violet"]
        self.AVATAR_COLORS = AVATAR_COLORS
        # Bumped every time a NEW question becomes the active one
        # (drivers/factoid_engine.py::_apply_active_question) -- player
        # phones poll this to know when to clear their local selection and
        # show the new question instead of a stale one.
        self.quiz_round_id = 0
        # [{"initials": str, "correct": bool}, ...] for the round just
        # graded -- drives the "who got it right" / "NICE ROUND" scorecard
        # pages in graphics/matrix_canvas.py.
        self.quiz_last_round_results = []

        # Background pre-fetch queue (Section 1): up to TRACK_QUESTIONS_PER_TRACK
        # question dicts, pre-fetched for factoid_track_key and not yet asked
        # this session. Btn6 and the multi-question auto-advance loop both pop
        # from this list. drivers/factoid_engine.py owns writing to it.
        self.track_question_queue = []

        # Volume overlay: panel 6 shows VOL% + bar until this timestamp.
        self.vol_overlay_until = 0.0

        # Quiz mode answer selection.
        self.quiz_selected_index = -1
        self.quiz_locked = False
        self.round_any_correct = False  # multiplayer grade: did anyone (operator or a player) get it right
        self.quiz_graded_at = 0.0  # time.time() when grade_quiz_selection() ran

        # True when the currently-loaded quiz question is the local
        # placeholder (no real AI-sourced question available yet), so
        # the select/grade/DMX flow can still be tested end-to-end.
        self.quiz_is_test = False

        # --- Quiz API gate (Btn6 in DJ mode: fetch, auto-enters on success) ---
        self.quiz_gate_status = "idle"   # idle | fetching
        self.quiz_gate_key = ""
        self.quiz_gate_started_at = 0.0  # time.time() when the Btn6 fetch was kicked off
        self.coin_pop_flash_until = 0.0  # panel-3 "out of credits" indicator

        # --- Scoring ---
        self.quiz_score_correct = 0
        self.quiz_score_total = 0
        self.quiz_stats_until = 0.0  # score page shown on panels 1+2 until this time

        # --- DMX Fixture 1 (win/loss indicator lamp, also joins the idle
        # DJ-mode lightshow -- drivers/lighting_engine.py) ---
        self.fixture1_mode = "off"  # off | win | loss | idle
        self.fixture1_mode_set_at = 0.0

        # --- DMX amplified grade feedback: brief ALL-fixture strobe pulse
        # (fixtures 2-11) the instant an answer is graded, alongside
        # Fixture 1's own latched win/loss lamp above.
        self.fixture_flash_mode = ""   # "" | "win" | "loss"
        self.fixture_flash_until = 0.0

        # --- DJ-mode per-fixture-type look (2026-09-17) -- DMX uplighting,
        # marquee, and the outline/accent strip used to share one
        # dj_color_index/dj_theme_index pair; now each picks independently.
        # Tempo stays one shared clock (nothing asked to split BPM per
        # fixture) -- only color/theme/gradient decoupled. See
        # inputs/gamepad.py::handle_feature_select (Btn9) for how
        # dj_selected_feature picks which of the three Btn7/Btn8 apply to.
        self.dmx_color_index = 0
        self.dmx_theme_index = 0
        self.dmx_gradient_mode = "off"  # config.GRADIENT_MODES
        self.dmx_speed_div = 1  # 1/2/4 = DMX pattern at full/half/quarter tempo
        self.panel_leds_fx = True  # arcade-button LED animation during music (per-song off)

        self.marquee_color_index = 0
        self.marquee_theme_index = 0
        self.marquee_gradient_mode = "off"
        self.blank_lower_marquees = True  # panels 3-6 dark during normal DJ-mode dancing
        # DJ-dance animation dials (2026-10-05), per-song exceptions like the
        # above: reset to config.MARQUEE_DIAL_DEFAULTS on every track change.
        self.marquee_brightness = 100     # % of full
        self.marquee_speed = 100          # % of normal pace
        self.marquee_depth = 50           # contrast of confetti / twinkle (50 = the original look)
        self.marquee_off = False          # whole marquee dark while dancing to this song
        self.look_borrowed_from = ""  # track key this song's look was borrowed from (drivers/look_matcher.py)
        self.marquee_locate_until = 0.0   # admin "Show bounce centers" overlay
        self.show_paused = False  # admin pause: music + show clock held, lights stay on (blackout_engine.pause)
        self.blackout_active = False  # admin instant blackout/mute (drivers/blackout_engine.py)
        self.marquee_transition_start = 0.0  # track-change wipe (wled_engine._apply_transition)
        self.marquee_reveal_at = 0.0  # when the new look sweeps in (= matrix board-wipe hold end)
        self.transition_style = "wipe_lr"  # this song change's shape (config.TRANSITION_STYLES)
        self.transition_count = 0

        self.accent_color_index = 0
        self.accent_theme_index = 0
        self.accent_gradient_mode = "off"
        self.accent_palette_index = -1  # WLED "pal" id (config.ACCENT_PALETTE_NAMES), -1 = none, use accent_color_index's flat swatch instead
        self.accent_speed = 128  # WLED per-segment "sx" (0-255) -- applies to both the raw effect and, since
        # 2026-09-25, a preset's known segments (drivers/accent_engine.py::_send_preset())
        self.accent_brightness = 180  # WLED top-level "bri" (0-255) -- master dimmer; saved per song like accent_speed
        # (2026-09-28); applies uniformly whether raw or preset
        # Outline colors, WLED-style (2026-10-02): slot 1 "Fx" and slot 2 "Bg" as 0xRRGGBB, -1 = auto
        # (Fx follows accent_color_index's swatch, Bg is black). Saved per song, only when set.
        self.accent_fx_rgb = -1
        self.accent_bg_rgb = -1
        self.accent_colors_sent = None  # ((r,g,b) Fx, (r,g,b) Bg) the engine last chose for a raw look, else None
        self.accent_sound_enabled = False  # True = let WLED's own AudioReactive effect run
        self.accent_preset_id = -1  # WLED saved-preset id (config.ACCENT_PRESETS), -1 = none, use the raw effect/color above
        self.accent_preset_color_index = -1  # DJ_COLOR_PALETTE override for the preset's segments, -1 = preset's own colors
        self.accent_orchestrator_enabled = True  # False = stop sending any commands to the outline board (design presets live in WLED's own app while the show keeps running)

        self.dj_selected_feature = "dmx"  # "dmx" | "marquee" | "outline"
        # DMX-side confirm flash for Btn9 (marquee/outline get their own
        # self-contained flash() calls on their respective drivers instead).
        self.dj_feature_flash_color = None
        self.dj_feature_flash_until = 0.0

        self.tempo_tap_times = []
        self.dj_tempo_period = 0.6
        self.tempo_flash_at = 0.0
        # --- Hot Track confirmation flash (drivers/hot_track_engine.py) ---
        # 0.0 = no flash in progress. Set the instant AI trivia becomes
        # ready for a priority-armed YouTube import; self-clears once
        # graphics/matrix_canvas.py::_draw_hot_track_flash finishes its
        # 4-phase sequence.
        self.hot_track_flash_started_at = 0.0
        self.lighting_transition_started_at = 0.0  # 0 = no song-transition fade in progress
        # How long the song-intro BLACK stage holds for THIS transition.
        # Per-transition rather than a constant: an announced transition
        # holds black for the whole station VO so the twinkles fade up as
        # the voice-over ends, while a plain crossfade just uses
        # config.DMX_SONG_INTRO_BLACK_SECONDS.
        # (drivers/lighting_engine.py::trigger_song_transition)
        self.lighting_black_hold_seconds = 0.0
        # True between a song transition starting and the new track's look
        # being decided. The look is only chosen once -- from saved per-track
        # prefs if this track has any, otherwise randomly -- so the room sees
        # exactly one color/pattern change per song instead of a random pick
        # that a recall then immediately overrides.
        # (drivers/lighting_engine.py::trigger_song_transition)
        self.lighting_look_pending = False
        # Set once the operator touches tap-tempo for the current track.
        # Blocks a late-arriving online BPM from yanking the tempo out from
        # under a hand-dialed one. Cleared on every new track.
        self.tempo_operator_set = False
        # Mystery Band lighting sting (drivers/lighting_engine.py).
        self.mystery_light_flash_at = 0.0   # 0 = sting not running
        self.mystery_light_holding = False  # True = parked in blackout, awaiting the teaser
        self.mystery_light_release_at = 0.0  # when the fade back into the pattern began

        # --- Game-mode chase pace override window (win/loss) ---
        self.chase_pace_mode = "mid"   # mid | fast | slow
        self.chase_pace_until = 0.0

        # --- Gamepad button debounce (Btns 5-8) ---
        self.last_button_press_time = {}

        # --- Deck-switch / branding fetch cadence ---
        self.deck_change_count = 0

        # --- 70s/80s "Price Game" bonus round ---
        # Two-line Price Game banner: the abbreviated item ("Doz. Eggs") and
        # the when-line ("in 1984?"). Set by factoid_engine on every applied
        # question -- blank for non-price ones, which is how
        # graphics/matrix_canvas.py falls back to the normal layout.
        self.price_game_item = ""
        self.price_game_when = ""
        self.price_game_pending = False   # armed for the current track, waiting on Btn6
        self.price_game_decade = ""       # e.g. "70s", "90s", "2010s", "2020s"
        # The current track's AI-tagged release year (int) or None. Unlike
        # price_game_decade/pending this is NOT once-per-track-gated -- it
        # just mirrors whatever year is known for whatever's playing, so
        # Btn6 can ask drivers/price_bank_engine.py for a price question
        # from that same year (falling outward to the nearest year that
        # still has unused questions).
        self.track_release_year = None
        self.price_game_active = False    # True during the strobe/banner/question-wait intro
        self.price_game_phase = ""        # "strobe" | "banner" | "question_wait" | ""
        self.price_game_phase_started_at = 0.0
        # Btn6 (drivers/price_bank_engine.py, always-works local CSV path):
        # the drawn question sits here from the instant Btn6 is pressed
        # (synchronous, no fetch delay) until the "question_wait" phase ends
        # and applies it -- None means this round came from the AI-fetch
        # path instead (drivers/price_game_engine.py::update()).
        self.price_game_bank_question = None

        # --- Price Game Mode: background music + MIDI fader duck (Section 1) ---
        # Spans the whole round (intro + question + grading), independent of
        # price_game_active (which only covers the strobe/banner/question_wait
        # intro above) -- see drivers/price_game_engine.py.
        self.price_game_audio_active = False
        self.price_game_audio_entered_game = False  # True once MODE_GAME was seen this round
        self.price_game_audio_started_at = 0.0

        # Session-wide occurrence count: the round-robin index into
        # PRICE_GAME_CATEGORIES so consecutive rounds don't keep landing on
        # the same product type.
        self.price_game_occurrences = 0

        # --- Price Game Mode: product repetition cooldown ---
        # List of {"product": str, "round": int} entries, oldest first --
        # "round" is a snapshot of quiz_score_total (trivia rounds graded
        # this session) at the moment the product was asked. A product is
        # excluded from the AI prompt's candidate pool while
        # quiz_score_total - entry["round"] < config.PRICE_GAME_PRODUCT_COOLDOWN_ROUNDS.
        # See drivers/price_game_engine.py.
        self.price_game_product_history = []

        # --- DJ mode "Mystery Band" teaser (Section 2) ---
        # Artist keys (lowercased) already asked about via a real question
        # this session -- drivers/factoid_engine.py._apply_active_question()
        # populates this every time a question actually gets served.
        self.asked_artists = set()
        # 2026-11-14: songs that have had their "Who is this?" this show. Every
        # song gets the teaser (artists may repeat); only a replayed SONG skips it.
        self.mystery_asked_songs = set()
        self.asked_question_texts = set()  # every question served this session (ASK QUESTIONS asks unasked ones first)

        self.mystery_active = False        # teaser or reveal-blink in progress
        self.mystery_resolved = False       # True once the 10s window has expired unanswered
        self.mystery_started_at = 0.0
        self.mystery_track_key = ""         # factoid_track_key this mystery was armed for
        self.mystery_artist_key = ""        # normalized artist key for the current mystery
        self.mystery_artist_display = ""    # original-case artist name, for the identify question
        self.mystery_identify_question = None  # prebuilt "who is this" question dict, or None
        self.mystery_reveal_until = 0.0     # reveal-blink window end (set once resolved)

        # --- Auto-DJ (Section 4): track-length auto-advance ---
        self.auto_dj_enabled = config.AUTODJ_ENABLED_BY_DEFAULT
        self.auto_dj_track_key = ""             # mirrors factoid_track_key once confidently identified
        self.auto_dj_track_started_at = 0.0
        self.auto_dj_track_duration = config.AUTODJ_DEFAULT_TRACK_SECONDS
        self.auto_dj_overlay_text = ""          # "AUTO ON" / "AUTO OFF", panel 3
        self.auto_dj_overlay_until = 0.0

        # --- Auto-advance after quiz: once every question for the track has been
        # asked AND the leaderboard has been shown, skip ahead to the next song
        # (drivers/auto_dj_engine.py::_quiz_done_advance_due). Remote toggle.
        self.auto_advance_after_quiz = config.AUTO_ADVANCE_AFTER_QUIZ_BY_DEFAULT
        self.autoadv_questions_asked = 0          # questions shown on the current track
        self.autoadv_need_leaderboard = False     # a question ran; idle cycle must show the leaderboard
        self.autoadv_leaderboard_reviewed = False # leaderboard has fully played since the last question
        self.autoadv_track_key = ""               # track the three counters above belong to
        self.autoadv_linger_pct = config.AUTO_ADVANCE_LINGER_DEFAULT_PCT  # remote slider, 0-100
        self.autoadv_done_at = 0.0                # when this track's quiz finished (0 = not yet)

        # --- Auto-DJ: overlapping station-announcement transition ---
        self.auto_dj_announcement_played = False  # True once this cycle's VO has fired
        self.auto_dj_transition_at = 0.0           # scheduled time to fire the deck-start+TrackSearch transition (0 = not scheduled)

        # --- Auto-Announcement toggle: Gamepad Btn1, DJ mode only ---
        self.auto_announce_enabled = config.AUTO_ANNOUNCE_ENABLED_BY_DEFAULT
        self.auto_announce_overlay_text = ""    # "v ON" / "v OFF", panel 3
        self.auto_announce_overlay_until = 0.0

        # --- Game SFX (ding/buzzer/bigwin/coin/buzz_short) admin toggle ---
        self.sfx_enabled = config.SFX_ENABLED_BY_DEFAULT
        # Sweepers (song-change + medley whooshes) muted separately from the game
        # SFX since 2026-10-27 -- the operator mutes sweepers far more often.
        self.sweepers_enabled = config.SFX_ENABLED_BY_DEFAULT

        # --- Mystery-teaser defer point (drivers/deck_orchestrator.py sets
        # this on an announced transition; drivers/mystery_band_engine.py
        # waits for it before arming the "Who is this?" teaser) ---
        self.mystery_defer_until = 0.0

        # --- Announcement tag-phrase banner (top 2 panels, during a
        # station announcement VO's dark board-wipe) ---
        self.announcement_banner_from = 0.0
        self.announcement_banner_until = 0.0
        # Basename of the audio/announcements/ file that most recently
        # played -- drivers/announcement_engine.py's text table is keyed by
        # this, and the admin "Last Announcement Text" field reads/writes
        # whichever entry this currently points to (drivers/deck_orchestrator.py
        # sets it the instant that file is picked to play).
        self.last_announcement_filename = ""
        # Forces the banner to show THIS exact text instead of looking up
        # last_announcement_filename's per-file caption -- used for the
        # Trivia Night show flow's first-song sweeper-only transition
        # (drivers/deck_orchestrator.py::trigger_sweeper_only_track_move()),
        # which has no announcement file at all to key a caption off of.
        # "" means "no override, use the normal per-file lookup" -- cleared
        # by every real announced transition so a stale override can never
        # leak onto a later real announcement's banner.
        self.announcement_banner_text_override = ""

        # --- Idle-matrix content cycle: START GAME prompt -> leaderboard ->
        # dancing animations, panels 3-6 in DJ mode (drivers/idle_cycle_engine.py) ---
        self.idle_cycle_phase = "start_game"   # "start_game" | "leaderboard" | "goal" | "dancing"
        self.idle_cycle_phase_started_at = 0.0
        self.idle_dance_seconds = config.IDLE_DANCE_SECONDS  # this dancing turn's length (a Technical Dreams demo slice runs longer)
        self.idle_cycle_leaderboard_page = 0
        self.idle_cycle_goal_page = 0
        # Which per-theme animation set (graphics/animations.py::IDLE_THEMES)
        # layers on top of the general pool for the "dancing" phase.
        # Operator-selectable in the admin panel; see
        # web/remote_server.py::/api/idle/theme.
        self.idle_theme = config.IDLE_THEME_DEFAULT
        # idle_theme above is what's showing now; this is the operator's
        # general theme, and a song's own/energy theme overrides it per track
        # (drivers/light_prefs_engine.py::resolve_idle_theme).
        self.idle_theme_base = config.IDLE_THEME_DEFAULT
        self.idle_theme_auto = config.IDLE_THEME_AUTO_BY_ENERGY_DEFAULT
        self.idle_theme_source = "general"  # "song" | "decade" | "slow" | "fast" | "dark" | "general" -- why idle_theme is what it is
        # This song's energy tag: inside a theme, animations marked for
        # "slow" or "fast" only are dealt to matching songs (graphics/animations.py).
        self.idle_theme_energy = ""

        # --- Era-trivia once-per-game scheduling (drivers/factoid_engine.py) ---
        # game_active tracks whether we're mid-game (reset False whenever
        # game mode is exited back to DJ mode, or after a win); the next
        # question served after that starts a fresh count.
        self.game_active = False
        self.game_question_count = 0
        self.era_question_used_this_game = False
        # Displayed on the matrix idle GOAL PAGE ("ROUND N") -- incremented
        # each time a new game starts after a completed win
        # (inputs/gamepad.py::_maybe_reset_after_win()). Starts at 1 for
        # the first game of the session, not 0.
        self.game_round_number = 1

        # --- Live round clock: 30s timeout + auto-grade-when-all-answered
        # (drivers/live_round_engine.py), and teaser-decoupled client
        # answering (drivers/mystery_band_engine.py) ---
        self.round_deadline_at = 0.0
        self.round_timeout_seconds = 0.0
        self.round_timed_out = False
        self.round_first_answer_at = 0.0
        # Manual backup skip (2026-09-18, drivers/simon_engine.py::
        # poll_hardware()): set True by ANY panel button press while a
        # graded round is just sitting in its post-grade wait (celebration
        # hold, correction-text hold, or the stats page) with nothing else
        # live to score -- graphics/matrix_canvas.py::_render_quiz_mode()
        # consumes it the very next frame to jump straight past whatever's
        # left of that wait, in case it's running long (e.g. a True/False
        # question whose correct answer is False but never got a
        # correction string back, holding on a bare "FALSE" with nothing
        # explaining why for the full celebration_hold duration).
        self.quiz_skip_wait_requested = False
        # player_id of whoever earned the mystery-question first-correct
        # bonus this round ("" most of the time -- only set on the
        # identify_band question, cleared every _grade_multiplayer_round()).
        self.round_bonus_player_id = ""
        # Who locked in the right answer first, decided the moment that lock
        # arrives (web/remote_server.py's /api/player/lock) so the winner's
        # phone can show the bonus at the reveal without waiting. Reset per
        # question (factoid_engine._apply_active_question()).
        self.round_first_correct_pid = ""
        # Phone "Listen to the show" checkbox: hidden unless the running
        # saved show turns it on (Show Designer, show_library "listen").
        self.listen_enabled = False

        # --- Win sequence: duck music, applause, restore, then reset on
        # next game entry (drivers/win_sequence_engine.py) ---
        self.game_win_score = config.GAME_WIN_SCORE  # operator-editable (web/static/index.html)
        self.game_winner_player_id = ""
        self.win_sequence_active = False
        # 2026-12-17 (operator): a goal-reaching answer is shown first; the win sequence starts
        # config.WIN_ANSWER_SHOW_SECONDS later (drivers/win_sequence_engine.py::start_after_answer)
        self.win_pending_player_id = None
        self.win_pending_at = 0.0
        self.win_sequence_phase = ""     # "duck" | "applause" | "restore"
        self.win_sequence_started_at = 0.0
        self.win_applause_ends_at = 0.0

        # --- Post-win intermission (drivers/win_sequence_engine.py starts
        # this the instant the duck+applause+restore sequence finishes) ---
        self.intermission_minutes = config.INTERMISSION_MINUTES_DEFAULT  # operator-editable
        self.intermission_active = False
        self.intermission_ends_at = 0.0
        # Intermission stats page + song-finish hold (2026-11-14). The round
        # winner is remembered here because every score is reset the moment
        # intermission starts; "tonight's leader" reads show_cumulative_scores.
        self.last_round_winner_initials = ""
        self.last_round_number = 0
        # Rounds (drivers/round_engine.py)
        self.rounds = []                # the running show's round list; [] = endless standard trivia rounds
        self.round_index = 0            # 0-based index of the round running now (the NEXT one during an intermission)
        self.round_type = "trivia"
        self.round_solo_game = ""       # a solo_challenge round's game: "simon" | "cliffhanger" | "" (host picks; older shows)
        self.round_name = "Round 1"
        self.round_goal = 0
        self.round_song_limit = 0       # songs the round may use before it is called on points (0 = no limit)
        self.round_start_transition = 0  # transition_count when the round began
        self.round_results = []         # finished rounds this night
        self.round_wheel_pending = False  # the round opens with a wheel spin before its first song (show_runner)
        self.round_decade = ""            # the round's declared decade ("1980s"; "" = any): its spin lands there, its songs come from it
        self.round_special_count = 0      # price questions asked / medley clips played in a non-trivia round
        self.ff_intro_started_at = 0.0    # Fastest Finger / "Wait, how much?" intro running since (0 = not running)
        self.ff_intro_kind = "ff"         # which intro: "ff" (Fastest Finger) | "whm" ("Wait, how much?")
        self.last_round_reason = ""     # why the last round ended: "goal" | "songs" | "operator"
        # Final standings of the round that just ended (frozen before scores
        # reset) so phones can show them during intermission (2026-11-16).
        self.last_round_board = []
        # True once the countdown hits zero while a song is still playing:
        # intermission (and its question hold) carries on until that song ends.
        self.intermission_finishing = False
        self.intermission_finish_transition = 0
        # Web remote Pause/"set remaining time" controls (2026-08-12), for
        # the "crowd's taking too long to get ready" case. While paused, the
        # countdown freezes at intermission_paused_remaining instead of
        # ticking down against intermission_ends_at -- see
        # drivers/win_sequence_engine.py::get_intermission_remaining_seconds(),
        # the single source of truth every display/check reads through.
        self.intermission_paused = False
        self.intermission_paused_remaining = 0.0

        # --- Btn1 hold: confidence/availability status overlay (panel 3) ---
        # True for as long as Btn1 is physically held past the tap/hold
        # threshold; on release it goes False but overlay_until keeps the
        # icon showing for BTN1_HOLD_OVERLAY_PERSIST_SECONDS more, so the
        # render check is `btn1_hold_overlay_active or t < btn1_hold_overlay_until`.
        self.btn1_hold_overlay_active = False
        self.btn1_hold_overlay_until = 0.0

        # --- CPU temp overlay (2026-08-20, panel 5) --- True for as long
        # as the joystick button/combo configured on the Joy Assign page
        # (drivers/joystick_bindings.py's CPU-temp trigger) is held --
        # no persistence window like Btn1's, hides the instant it's
        # released. Set by inputs/gamepad.py's per-frame hardware poll,
        # read by graphics/matrix_canvas.py's overlay draw.
        self.cpu_temp_overlay_active = False

        # --- Btn3 hold: swear-tag toggle confirmation (panel 4) ---
        # True for as long as Btn3 is physically held after a press flips
        # the last-played announcement's swear tag; hides immediately on
        # release, no persistence window. btn3_swear_toggle_text holds
        # which confirmation ("*#@!" tagged / "a-ok" untagged) to show --
        # see inputs/gamepad.py::toggle_last_announcement_swear().
        self.btn3_swear_toggle_active = False
        self.btn3_swear_toggle_text = ""

        # --- Space Invaders mini-game (DJ-mode Btn1+Btn3 combo Easter egg) ---
        # Entered/exited/simulated by drivers/space_invaders_engine.py,
        # rendered by graphics/matrix_canvas.py::_render_space_invaders.
        self.si_player_x = 0.0
        self.si_bullets = []          # [{"x","y"}, ...] player projectiles, traveling up
        self.si_invaders = []         # [{"x","y","alive"}, ...] formation grid
        self.si_explosions = []       # [{"x","y","started_at"}, ...] brief hit-flash markers
        self.si_direction = 1         # formation sweep direction: 1 right, -1 left
        self.si_last_tick_at = 0.0
        self.si_tick_interval = config.SI_INVADER_TICK_START_SECONDS
        self.si_last_fire_at = 0.0
        self.si_score = 0
        self.si_wave = 1

        # --- Simon memory mini-game --- reachable via the joystick's secret
        # combo Easter egg (config.SIMON_ENTRY_BUTTONS, DJ mode) or the
        # physical arcade buttons (config.SIMON_HW_BUTTON_PINS, any mode
        # while a live show is running -- see drivers/simon_hardware.py).
        # Entered/exited/simulated by drivers/simon_engine.py, rendered by
        # graphics/matrix_canvas.py::_render_simon.
        self.simon_sequence = []        # [0-3, ...] full sequence so far, oldest first
        self.simon_round = 1
        self.simon_phase = "playback"   # "intro" | "get_ready" | "playback" | "input" | "fail" | "score_review"
        self.simon_playback_index = 0
        self.simon_playback_step_started_at = 0.0
        self.simon_input_index = 0
        self.simon_active_pad = None    # 0-3 currently lit pad, or None
        self.simon_active_pad_until = 0.0
        self.simon_active_pad_held = False  # True while a physical button is held (release-driven, ignores simon_active_pad_until) -- see drivers/simon_engine.py's press()/release()
        self.simon_fail_started_at = 0.0
        self.simon_source = "joystick"  # "joystick" | "hardware" -- governs what happens after the loss flash (restart vs. return to DJ)
        # Tipsy Simon round (2026-12-12, drivers/simon_round.py): "go" = 1 UP / GO! waiting for green,
        # "final" = the closing score screen; simon_source "round".
        self.simon_go_started_at = 0.0
        self.simon_final_started_at = 0.0
        self.simon_final_rounds = 0
        self.simon_final_points = 0
        # Tipsy Simon game-over stages (2026-12-13, drivers/simon_round.py): "" | "dethroned" | "tally" |
        # "gameover" | "newplayer" -- all inside simon_phase "final"
        self.simon_stage = ""
        self.simon_stage_at = 0.0
        self.simon_team_label = ""          # the team at the controls (top of the board), "" = 1 UP
        self.simon_dethroned_team = ""      # the champion just beaten
        self.simon_tally_step = 0.25        # seconds per round in the count-up
        self.simon_best_label = ""          # best game so far this round: team
        self.simon_best_points = 0
        # Cliffhanger's closing tally (2026-12-12): when it began (0 = none), the change, the team.
        self.cliff_tally_at = 0.0
        self.cliff_tally_points = 0
        self.cliff_tally_team = ""
        self.simon_intro_started_at = 0.0
        self.simon_last_input_at = 0.0  # reset on entering "input" and on every press -- drives the 20s no-input timeout
        self.simon_get_ready_started_at = 0.0
        self.simon_score_review_started_at = 0.0
        self.simon_word = ""              # surprise adjective flashed on the top strip in deep rounds
        self.simon_word_until = 0.0
        self.simon_word_pad = -1

        # --- Web remote virtual D-pad (no-hardware-gamepad fallback) ---
        # Mirrors a physical held direction: inputs/gamepad.py's
        # _held_space_invaders_direction() treats this the same as a held
        # key/hat/axis for as long as it hasn't expired. The remote's
        # touchstart/touchend handlers set/clear it directly, and also
        # re-POST every couple hundred ms while held as a dead-man's-switch
        # so a dropped connection can't leave the cannon drifting forever.
        self.web_si_direction = 0
        self.web_si_direction_expires_at = 0.0

        # --- Master AI Suppress checkbox (Feature Update, desktop overlay
        # panel): when True, blocks new AI cleanup / trivia-prefetch / Price
        # Game question requests. Cached/local content keeps working since
        # it costs nothing. Default OFF (unchecked). ---
        self.ai_suppressed = False

        # --- Westminster "Bat Clock" top-of-hour event (Feature Update) ---
        # See drivers/westminster_engine.py for the phase machine.
        self.westminster_active = False
        self.westminster_phase = ""  # "" | "flash" | "particles" | "readout"
        self.westminster_phase_started_at = 0.0
        # Sequence-wide clock (independent of the per-phase timer above) --
        # drives the DMX kill/strobe/UV-ramp sub-sequence, whose timing
        # doesn't need to line up with the matrix phase durations.
        self.westminster_started_at = 0.0
        self.westminster_strobe_count = 0  # randomized 1-3 per sequence
        # Volume snapshot taken before the audio duck, so it can be
        # restored exactly once the chime finishes (Auto Voice ON only).
        self.westminster_pre_mute_volume = 100
        self.westminster_chime_ends_at = 0.0
        # -1 sentinel: no hour fired yet this session. Set to the local
        # hour (0-23) the instant the automatic top-of-hour trigger fires,
        # so it can't re-fire again within the same hour.
        self.westminster_last_fired_hour = -1
        # [{"x","y","vx","vy"}, ...] -- lightweight particle scatter for the
        # "particles" phase, dealt once on phase entry (same style as the
        # existing Space Invaders si_bullets/si_explosions state above).
        self.westminster_particles = []

        # --- Trivia Night Show Flow (2026-08-13): Setup -> Countdown ->
        # scripted open -> live show -> scripted close. Sits ABOVE self.mode
        # (DJ/GAME/SPACE_INVADERS), which keeps working unmodified during
        # "live" -- this only owns the bookends. See drivers/show_engine.py.
        self.reveal_sweeper_at = 0.0  # time.time() when a song-change wipe clears the banner and reveals the question: play a sweeper then
        self.setup_blank = False   # admin START NEW GAME: panels/HDMI stay blank in "setup" until the show starts or a panel button is pressed
        self.setup_music = False   # admin START NEW GAME (2026-12-02): the music plays on through Setup, song after song, until the next show goes to BLACK
        self.show_phase = "setup"  # "setup" | "countdown" | "dark" | "intro" | "live" | "outro"
        self.show_phase_started_at = 0.0
        # Decade wheel of the scripted open (drivers/show_engine.py): the
        # target is rolled when the intro starts so the LED wheel can spin to
        # it; the chosen decade is only "set" (and a song cued from it) once
        # the wheel lands. Both reset by begin_intro().
        self.show_wheel_target = ""        # e.g. "1970s" -- where the wheel will stop
        self.show_wheel_landed = False     # True once the wheel has stopped and the decade is set
        self.show_chosen_decade = ""       # the landed decade, kept after the intro ends
        # Epoch timestamp for a scheduled "Start Game at 7PM" -- 0 means no
        # scheduled start is armed (operator used "Start Game" immediately,
        # or hasn't started anything yet).
        self.show_scheduled_start_at = 0.0
        # Set once, when the outro begins: the champion banner text (e.g.
        # "ABC WINS TRIVIA NIGHT!", possibly multiple tied initials joined
        # "&", or a generic thanks-for-playing line if nobody scored) and
        # the epoch timestamp ShowEnd.mp3 is expected to finish -- both the
        # LED banner-vs-contact-card swap (matrix_canvas.py) and the DMX
        # twinkle-vs-fade-to-black swap (lighting_engine.py) key off the
        # same timestamp so they can never drift out of sync with each other.
        self.show_outro_message = ""
        self.show_outro_message2 = ""      # a night's last show: stage two ("...AND THE NIGHT!" / "Y WINS TRIVIA NIGHT!")
        self.show_outro_enabled = True   # the loaded show's "outro" setting (False = straight to blackout + mellow music)
        self.show_outro_music_ends_at = 0.0

        # --- Panel Show Maker + saved shows (2026-10-17, docs/panel_show_maker_design.md) ---
        # show_phase "setup" is now the boot menu on the LED panels
        # (drivers/panel_menu.py); the old Setup screen, its AUTO countdown and
        # the unattended jukebox auto-start are gone.
        self.show_selected = ""            # saved show (drivers/show_library.py) the next start runs
        self.show_hands_off = False        # this show was started by the 90s hands-off timer
        self.show_intro_waiting = False    # intro theme looping under the host until a button press
        # Practice round (2026-12-03, drivers/show_engine.py): set from the music's start until the show
        # moves on; the question itself is a normal one with factoid_category "practice" (never scored).
        self.show_practice_started_at = 0.0
        self.show_practice_wipe = False     # the open's "Let's Play" is up and slides away first
        self.show_practice_done = False     # practice over, the wheel / first song not in yet
        self.show_practice_hold = False     # practice over, its song playing out (or a button): the board cycles
        self.show_practice_music_ends_at = 0.0   # when the practice song's one play-through ends
        # A night (2026-12-03): several saved shows in a row (Setup page). Between shows the
        # intermission runs with night_break set (config.NIGHT_BREAK_MINUTES), then the next show loads.
        self.night_shows = []               # show names in order; [] = a single show
        self.night_index = 0                # which of night_shows is running
        self.night_break = False            # the intermission between two shows
        self.night_prev_show = ""           # the show that just ended (phones' board title)
        self.night_started_at = 0.0         # when the night's first show began its intro (remote's night bar)
        self.night_scores = {}              # player_id -> points over the night's finished shows (2026-12-12)
        # RESUME (2026-12-15, drivers/failover_engine.py): one id per started show -- a night's shows
        # share it -- so the resume save knows a NEW run began (the old save moves to "previous").
        self.show_run_id = ""
        # A resumed song whose question was already graded: no question again for it (one shot).
        self.resume_skip_question_key = ""
        # The running show's outro came from the host stopping it (panel STOP), not its natural end.
        self.show_end_by_host = False
        self.show_ended_at = 0.0            # when the show's outro began (remote's bars read "finished", 2026-12-12)
        self.show_song_ending = ""         # saved ending of the playing song: "" | "full" | "quiz" | "cut"
        self.show_spin_active = False      # a wheel spin (or the fade/stab around it) owns the show right now
        self.show_wheel_started_at = 0.0   # when the wheel began spinning (0 = not spinning)
        self.show_wheel_spin_seconds = 3.0 # how long this spin lasts before it lands
        self.show_require_decade = False   # a show only plays songs whose decade is tagged
        self.show_energy_max = 0           # after-show background music: energy_rank cap (0 = off)
        self.show_background = False       # after the outro: easy-listening music until a panel press
        self.board_wipe_fresh = False      # next song wipe starts from a black board (no snapshot)
        self.show_first_song_pending_at = 0.0  # show went live, first song's wipe not fired yet: panels held black

        # --- Jukebox mode (2026-09-29): while questions_suppressed is True no
        # questions are asked (no Mystery Band teaser, no white/dark question
        # lighting) -- the rig is just a jukebox. The blue arcade button opens
        # a "TRIVIA QUESTION?" confirm (trivia_confirm_active, rendered by
        # graphics/matrix_canvas.py); green = yes turns questions on.
        self.medley_active = False
        self.medley_count = 0              # songs in the running medley (progress bar on panels 1+2)
        self.medley_pos = 0                # 1-based index of the hook playing now (0 = not started)
        # "This is <artist>" true/false game inside a medley (drivers/medley_game.py).
        # Runs only when questions aren't suppressed and this is on.
        self.medley_game_enabled = True
        self.medley_q = None               # the open statement (dict) or None
        self.medley_reveal = None          # the last statement's answer, shown briefly
        self.medley_scores = {}            # player_id | "PANEL" -> {initials, points, answered}
        self.medley_results = []           # end-of-medley leaderboard rows
        self.medley_results_until = 0.0
        self.medley_bed_hold = False       # vocal-drop bed: winner screen held until any panel button
        self.medley_songs_total = 0
        self.medley_sweeper_mode = config.MEDLEY_SWEEPER_MODE_DEFAULT  # "off" | "medley" | "all"
        self.questions_suppressed = False  # jukebox mode: no questions asked (a show saved with QUESTIONS NO, or the encore)
        # Show-wide "hold the DMX uplights solid" override (remote Show panel):
        # while on, the uplights stay one color at one brightness and every
        # flash/chase/theme effect is suppressed. A show setting, so it
        # survives game resets like the other show_* fields.
        self.show_dmx_hold = False
        self.show_dmx_hold_color_index = 0
        # Override Color off = the hold uses each song's own look color
        # (still solid); on = the swatch above.
        self.show_dmx_hold_override_color = False
        self.show_dmx_hold_brightness = 100   # percent, 0-100
        # 2026-12-11: the hold settings are saved to dmx_hold.json on every
        # change (remote_server /api/show/dmx-hold), so they also survive
        # app restarts and reboots, not just shows and nights.
        load_dmx_hold(self)
        self.trivia_confirm_active = False
        self.trivia_confirm_until = 0.0
        # Blue, same "setup" window: kicks off a Bluetooth gamepad reconnect
        # (drivers/bluetooth_engine.py::reconnect_paired_devices_async()).
        # text is shown on panels 1+2 in place of the AUTO countdown banner
        # until `until` (wall-clock epoch) passes -- CONNECTING... the
        # instant blue is pressed, then SUCCESS/NO GAMEPAD once the
        # background reconnect attempt resolves.
        self.gamepad_connect_feedback_text = ""
        self.gamepad_connect_feedback_until = 0.0

        # --- Music-matching filters (Setup page checkboxes) -- wires the
        # music_metadata_engine tags (previously unwired, "Phase 3") into
        # drivers/deck_orchestrator.py's next-track picking for the
        # duration of tonight's show. Untagged tracks pass through
        # unfiltered (permissive default -- only ~90% of the library is
        # tagged; treating "unknown" as "exclude" would silently starve the
        # rotation). Reset to defaults (all False / empty) each time the
        # Setup page is (re)saved.
        self.show_exclude_explicit = False
        self.show_exclude_slow_dance = False
        self.show_exclude_never_charted = False
        self.show_allowed_genres = []  # empty = no genre restriction
        self.show_allowed_decades = []  # empty = no decade restriction
        self.show_base_decades = []     # the show's own range (rounds narrow it to their decade, round_engine.begin_round)

        # --- Auto Final Round: the round number, if any, whose win ends the
        # night (outro) instead of starting the normal intermission. Set
        # once at Start Game time from the Setup page's computed round
        # estimate; None if "Auto Final Round" wasn't checked, meaning only
        # the manual STOP GAME button ends the night. See the new branch in
        # drivers/win_sequence_engine.py's win-restore completion.
        self.show_final_round_number = None

        # --- Cumulative night-long scoring (2026-08-13): additive on top of
        # the existing per-round state.quiz_players[...]['score'] (which
        # still resets to 0 every intermission and still drives the
        # existing game_win_score round-win trigger, completely unchanged).
        # player_id -> running total across every round played tonight,
        # accumulated the instant a round's winner is detected (or on a
        # manual mid-round Stop Game) via
        # drivers/win_sequence_engine.py::_accumulate_round_scores(). Reset
        # to {} each time a new show starts. Read by the outro sequence to
        # crown "<INITIALS> WINS TRIVIA NIGHT!" (or a generic thanks-for-
        # playing message if empty, or multiple tied initials joined "&").
        self.show_cumulative_scores = {}

        # --- Application shutdown (Feature Update) ---
        # Set True by any of the three shutdown triggers (web remote button,
        # gamepad Btn5+Btn1 5s hold combo, or the ordinary pygame QUIT/ALT+F4
        # path setting it implicitly via the main loop) -- main.py's game
        # loop checks this every frame and, once True, breaks out to run the
        # single shared graceful-shutdown sequence (cache saves, DMX
        # blackout, driver stop) instead of each trigger duplicating it.
        self.shutdown_requested = False
        self.shutdown_reason = ""

        # Set True only by the admin "SHUT DOWN PI" path (web remote or the
        # exterior GPIO button, once wired -- see pi_deploy/README.md) --
        # tells main.py's teardown block to actually power off the Pi
        # (`sudo shutdown -h now`) after the ordinary app teardown above
        # finishes, instead of just exiting the Python process. Left False
        # for the other three shutdown_requested triggers and for SIGTERM
        # (an OS-initiated shutdown is already in progress in that case --
        # the app just needs to exit cleanly, not request a second one).
        self.poweroff_after_exit = False
        # Admin "RESTART PI" (2026-09-21) -- same idea as poweroff_after_exit
        # above but `sudo reboot` instead, so the Pi comes back on its own
        # instead of staying off. Needs its own passwordless sudoers entry
        # (see pi_deploy/README.md) since the existing one only covers the
        # exact `/sbin/shutdown -h now` invocation.
        self.reboot_after_exit = False
        # "RESTART APP" (2026-09-21, replaces the old unconditional
        # "SHUTDOWN APP" button on the web remote) -- tells main.py's
        # teardown block to relaunch itself (os.execv) after the ordinary
        # app teardown above finishes, instead of just exiting. Lets an
        # operator recover from a stuck/misbehaving app (e.g. the audio
        # mixer wedged at boot, see project history) without needing
        # physical/SSH access to the Pi.
        self.restart_app_after_exit = False

    @property
    def lights_out(self):
        """Every light output dark: admin blackout, or the after-show mellow music
        (show_background) -- unlike blackout, the audio keeps playing."""
        return self.blackout_active or self.show_background

    # --- Intermission sound hold (2026-11-29, operator): during an intermission the spoken
    # announcements, the sweepers (song-change / medley whooshes) and the game sound effects are all
    # off, whatever their checkboxes say. The checkboxes themselves are never changed: reading one of
    # these three gives "operator's setting AND not in an intermission", so the moment the intermission
    # ends -- on its timer, by the operator's skip, a show stop or a reset -- every one of them is back
    # exactly as the operator left it. Writing one sets the operator's setting (the *_setting fields);
    # the toggles flip the setting, never the held value.
    @property
    def sound_held_for_intermission(self):
        return bool(self.__dict__.get("intermission_active"))

    @property
    def auto_announce_enabled(self):
        return self.auto_announce_setting and not self.sound_held_for_intermission

    @auto_announce_enabled.setter
    def auto_announce_enabled(self, v):
        self.auto_announce_setting = bool(v)

    @property
    def sweepers_enabled(self):
        return self.sweepers_setting and not self.sound_held_for_intermission

    @sweepers_enabled.setter
    def sweepers_enabled(self, v):
        self.sweepers_setting = bool(v)

    @property
    def sfx_enabled(self):
        return self.sfx_setting and not self.sound_held_for_intermission

    @sfx_enabled.setter
    def sfx_enabled(self, v):
        self.sfx_setting = bool(v)

    def set_status(self, msg, duration=2.0):
        self.status_msg = msg
        self.msg_timer = time.time() + duration

    def set_message(self, msg, duration=2.0):
        self.set_status(msg, duration)

    def toggle_mode(self):
        self.mode = self.MODE_GAME if self.mode == self.MODE_DJ else self.MODE_DJ
        self.set_message("MODE: DJ" if self.mode == self.MODE_DJ else "MODE: GAME")

state = State()