# web/remote_server.py
"""Local web remote control: a small FastAPI app served by uvicorn on a
background daemon thread, giving a second person (e.g. a co-host with a
phone) a mobile-friendly view of now-playing/quiz/Auto-DJ state plus
remote controls for quiz answers, Auto-DJ timing, mixer volume, and DMX
scene overrides. Self-starts at import time (same "import triggers
background work" convention as drivers/rekordbox_driver.py and
drivers/midi_driver.py) -- main.py just needs `from web import
remote_server` for the side effect.

All endpoints read/write the existing global `state` and call existing
driver/action functions directly -- no game-logic duplication. See the
Threading/Concurrency notes in the feature plan: request handlers run on
uvicorn's own thread(s), separate from the main pygame loop; state writes
here aren't mutex-protected against the main thread, which is an accepted
trade-off at human input speed for a live-show control surface."""
import asyncio
import io
import json
import os
import queue
import threading
import time
import uuid
from typing import Optional

import config
from state import state
from drivers import deck_orchestrator
from drivers import auto_dj_engine
from drivers import space_invaders_engine
from drivers.midi_driver import handle_dj_volume, set_dj_volume
from drivers import token_tracker
from drivers import branding_engine
from drivers import announcement_engine
from drivers.music_library import music_library, SUPPORTED_EXTENSIONS, sanitize_track_key
from drivers import music_metadata_engine
from drivers import youtube_import_engine
from drivers import win_sequence_engine
from drivers import show_engine
from drivers import show_library
from drivers import show_runner
from drivers.dmx_driver import dmx
from drivers import led_bridge
from drivers import tunnel_engine
from drivers import net_health_engine
from drivers import bluetooth_engine
from drivers import audio_stream_bridge
from drivers import factoid_engine
from drivers import question_audit
from drivers import joystick_bindings
from drivers import simon_hardware
from drivers import accent_engine
from drivers import light_prefs_engine
from drivers import relay_engine
from drivers import medley_game
from drivers import player_profile
from drivers import results_archive
from drivers import category_round_engine
from drivers import track_record
from drivers import wled_fx_meta
from graphics.animations import deal_panel_animations
from web.net_info import get_lan_ip, get_play_url

# How long a single web-remote D-pad "move" request keeps the virtual
# direction alive (inputs/gamepad.py::_held_space_invaders_direction()) if
# the phone's touchend/stop ping never arrives -- a dead-man's-switch so a
# dropped connection can't leave the cannon drifting. The remote page
# re-POSTs well inside this window for as long as the button is actually held.
_WEB_SI_DIRECTION_HOLD_SECONDS = 0.5

try:
    import uvicorn
    from fastapi import FastAPI, File, Request, UploadFile
    from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
    from pydantic import BaseModel
except ImportError:
    uvicorn = None
    FastAPI = None

try:
    import qrcode
except ImportError:
    qrcode = None

_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
_INDEX_HTML_PATH = os.path.join(_STATIC_DIR, "index.html")
_PLAY_HTML_PATH = os.path.join(_STATIC_DIR, "play.html")
_LIBRARY_HTML_PATH = os.path.join(_STATIC_DIR, "library.html")
_QUESTIONS_HTML_PATH = os.path.join(_STATIC_DIR, "questions.html")
_SETUP_HTML_PATH = os.path.join(_STATIC_DIR, "setup.html")
_MEDLEY_EDIT_HTML_PATH = os.path.join(_STATIC_DIR, "medley_edit.html")
_COUNTDOWN_HTML_PATH = os.path.join(_STATIC_DIR, "countdown.html")
_JOYASSIGN_HTML_PATH = os.path.join(_STATIC_DIR, "joyassign.html")
_DESIGNER_HTML_PATH = os.path.join(_STATIC_DIR, "designer.html")
_SIM_HTML_PATH = os.path.join(_STATIC_DIR, "show_sim.html")
_BUTTONS_HTML_PATH = os.path.join(_STATIC_DIR, "buttons.html")
_CLIFF_HTML_PATH = os.path.join(_STATIC_DIR, "cliff.html")
_SIMON_HTML_PATH = os.path.join(_STATIC_DIR, "simon.html")
_ADMIN_PAGES = {"/", "/setup", "/pitch", "/designer", "/library", "/questions", "/medley-edit", "/joyassign", "/countdown", "/buttons", "/cliff", "/net"}

app = FastAPI(title="Game Show Orchestrator Remote") if FastAPI else None

# Compression (2026-10-18): pages + JSON go through the tunnel to every
# phone, so gzip them (/play is ~85 KB, a poll ~1-2 KB). Audio, the live
# MP3 stream, range requests and the host preview image pass untouched --
# gzip there buys nothing and would buffer the stream.
_NO_GZIP_PREFIXES = ("/api/audio/", "/api/library/audio", "/api/medley/clip",
                     "/api/shows/bed-audio", "/api/host/preview", "/api/tv/")


class _GzipExceptMedia:
    def __init__(self, app):
        from starlette.middleware.gzip import GZipMiddleware
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=500)

    async def __call__(self, scope, receive, send):
        if (scope["type"] == "http" and not scope["path"].startswith(_NO_GZIP_PREFIXES)
                and not any(k == b"range" for k, _ in scope.get("headers", []))):
            await self.gzip(scope, receive, send)
        else:
            await self.app(scope, receive, send)


if app is not None:
    app.add_middleware(_GzipExceptMedia)

    @app.middleware("http")
    async def _mark_operator_interaction_middleware(request: Request, call_next):
        # Panel menu hands-off rule (drivers/panel_menu.py): the admin
        # opening one of its pages, or any admin action, means someone is
        # running the rig -- no 90s hands-off start this boot. Guest actions
        # (/play, /api/player/*) from players' phones don't count.
        path = request.url.path
        if ((request.method == "POST" and not path.startswith("/api/player/"))
                or (request.method == "GET" and path in _ADMIN_PAGES)):
            from drivers import panel_menu
            panel_menu.mark_touched("admin remote")
        response = await call_next(request)
        # 2026-11-23: pages are always re-checked with the show machine. Without this a phone kept
        # running a pre-update copy of the admin remote (no Cliffhanger auto-switch) from its cache.
        # no-cache still lets the browser reuse its copy when the server says it hasn't changed (ETag).
        if (response.headers.get("content-type", "").startswith("text/html")
                and "cache-control" not in response.headers):
            response.headers["Cache-Control"] = "no-cache"
        return response

    # Admin password (web/remote_auth.py) -- added last, so it runs first.
    from web import remote_auth
    remote_auth.install(app)


# ICY metadata (2026-08-19, /api/audio/stream) -- see that endpoint's
# docstring. 8192 bytes matches classic Shoutcast's own default interval,
# the value the widest range of players/car stereos are tested against.
_ICY_METAINT = 8192


def _night_final():
    """Phones show Final Scores + the shareable results link from the outro on, and keep showing them
    through the after-show background music (2026-11-22) -- until an encore or the next show."""
    return state.show_phase == "outro" or bool(state.show_phase == "live" and state.show_background)


def _phone_text(q):
    """(question, choices) wording for a player's phone from a cached
    question dict: the long version when it has one that lines up with the
    choices, otherwise the short (LED) text."""
    choices = q.get("choices", [])
    long_choices = q.get("choices_long") or []
    if q.get("question_long") and len(long_choices) == len(choices):
        return q["question_long"], long_choices
    return q.get("question", ""), choices


def _phone_active_text():
    """Same, for the question that is live right now (state.factoid_*)."""
    if (state.factoid_question_long and state.factoid_long_pair == state.factoid_question
            and len(state.factoid_choices_long) == len(state.factoid_choices)):
        return state.factoid_question_long, state.factoid_choices_long
    return state.factoid_question, state.factoid_choices


def _ff_question():
    """Fastest Finger (2026-11-26): the open "This is <artist>" statement -- or, right after the last one
    closed, its reveal -- for the host's leaderboard header. None when there's neither."""
    from drivers import medley_game
    now = time.time()
    q = state.medley_q
    if q is not None and medley_game.enabled() and now < q["deadline"]:
        return {"qid": q["qid"], "idx": q["idx"], "shown": q["shown"], "real": q["real"],
                "is_true": q["is_true"], "answers": dict(q["answers"]), "open": True,
                "left": max(0.0, q["deadline"] - now), "total": max(0.1, q["deadline"] - q["started"])}
    rv = state.medley_reveal
    if rv is not None and now < rv["until"]:
        return {"qid": rv["qid"], "idx": None, "shown": rv["shown"], "real": rv["real"],
                "is_true": rv["was_true"], "answers": dict(rv["answers"]), "open": False}
    return None


def _question_progress():
    """The host's blue question box (2026-11-26): which question this is on the current song, and how
    many the round has left. A trivia round ends on songs (or its points goal, sooner), so its count is
    this song's remaining questions plus TRACK_QUESTIONS_PER_TRACK for each song still to come -- an
    estimate ("about"). Price and Fastest Finger rounds count exactly."""
    from drivers import round_engine
    out = {"song_n": 0, "song_of": 0, "round_left": None, "round_approx": False, "round_n": 0, "round_of": 0}
    rt = state.round_type
    if rt == "fastest_finger":
        tot = state.medley_count or state.round_song_limit
        if tot:
            out["round_left"] = max(0, tot - max(1, state.medley_pos))
            out["round_n"], out["round_of"] = min(tot, max(1, state.medley_pos)), tot
        return out
    if state.factoid_category == "price_game" or rt == "wait_how_much":
        if state.round_song_limit:
            out["round_left"] = max(0, state.round_song_limit - max(1, state.round_special_count))
            out["round_n"] = min(state.round_song_limit, max(1, state.round_special_count))
            out["round_of"] = state.round_song_limit
        return out
    queued = len(state.track_question_queue or [])
    n = state.autoadv_questions_asked if state.autoadv_track_key == state.factoid_track_key else 0
    if n > 0:
        out["song_n"], out["song_of"] = n, n + queued
    if state.show_phase == "live" and rt == "trivia" and state.round_song_limit:
        songs_after = max(0, state.round_song_limit - max(1, round_engine.songs_in_round()))
        out["round_left"] = queued + songs_after * config.TRACK_QUESTIONS_PER_TRACK
        out["round_approx"] = True
    return out


def _live_verdicts():
    """Host-only (2026-11-26): player_id -> True/False for every team that has answered the current
    question, the moment it answers (the phones still see nothing until the reveal)."""
    ff = _ff_question()
    if ff is not None:
        return {pid: (ans == ff["is_true"]) for pid, ans in ff["answers"].items()}
    just_graded = state.quiz_locked and (time.time() - state.quiz_graded_at) < config.QUIZ_TF_CORRECTION_HOLD_SECONDS
    if not state.factoid_choices or (state.quiz_locked and not just_graded):
        return {}
    ci = state.factoid_correct_index
    if ci < 0:
        return {}
    return {pid: p.get("selected_index") == ci for pid, p in state.quiz_players.items() if p.get("locked")}


def _current_stream_title():
    if state.medley_active:
        return "Dance Medley"  # the artist/title would spoil the medley game
    title, artist = deck_orchestrator.get_now_playing()
    title = (title or "").strip()
    artist = (artist or "").strip()
    if title and artist:
        return f"{artist} - {title}"
    return title or artist or "Triviacade Music Trivia"


def _icy_metadata_block(title):
    """One ICY metadata frame: a single length byte (count of 16-byte
    units that follow, so payload is capped at 255*16=4080 bytes -- ample
    for "Artist - Title") plus the null-padded StreamTitle string itself."""
    payload = f"StreamTitle='{title}';".encode("utf-8", errors="replace")
    payload += b"\x00" * ((-len(payload)) % 16)
    length_units = min(255, len(payload) // 16)
    return bytes([length_units]) + payload[:length_units * 16]


def _track_status(confident, source):
    if not confident:
        return "UNAVAILABLE"
    return "CACHED" if source in ("db", "ai_cache") else "FRESH"


if app is not None:

    class VolumeDelta(BaseModel):
        delta: int = 5

    class DjLookSet(BaseModel):
        color_index: int | None = None
        theme_index: int | None = None
        gradient_mode: str | None = None
        palette_index: int | None = None  # outline-only (config.ACCENT_PALETTE_NAMES) -- ignored for dmx/marquee

    class BoolSet(BaseModel):
        enabled: bool

    class DmxSpeedSet(BaseModel):
        div: int

    class AccentSpeedSet(BaseModel):
        speed: int

    class LingerSet(BaseModel):
        pct: int

    class MarqueeDialsSet(BaseModel):
        brightness: Optional[int] = None
        speed: Optional[int] = None
        depth: Optional[int] = None
        off: Optional[bool] = None

    class AccentColorSet(BaseModel):
        slot: str            # "fx" (WLED slot 1) or "bg" (slot 2)
        rgb: str | None = None  # "#rrggbb", or empty/None = back to auto

    class AccentTransitionSet(BaseModel):
        song: str | None = None     # accent_engine.TRANSITION_STYLES key
        medley: str | None = None

    class AccentTransitionPreview(BaseModel):
        style: str

    class AccentFxFavorite(BaseModel):
        fx: int
        on: bool

    class AccentBrightnessSet(BaseModel):
        brightness: int

    class AccentPresetSet(BaseModel):
        preset_id: int
        color_index: int | None = None

    class IdleThemeSet(BaseModel):
        theme: str

    class SongThemeSet(BaseModel):
        theme: str = ""   # "" = automatic, "@general", or a theme name

    class AutoThemeSet(BaseModel):
        on: bool

    class TdTextSet(BaseModel):
        headline: str = ""
        scroller: str = ""

    class GameForce(BaseModel):
        category: str

    class BrandingSet(BaseModel):
        text: str

    class AnnouncementTextSet(BaseModel):
        text: str

    class RawDmxSet(BaseModel):
        channel: int
        value: int

    class DmxHeadHold(BaseModel):
        pan: Optional[float] = None
        tilt: Optional[float] = None
        seconds: float = 120.0

    class SimonHwLedTest(BaseModel):
        color: str

    class ArcadeButton(BaseModel):
        color: str
        down: bool

    class AccentMovieChase(BaseModel):
        all_panels: bool

    class WinScoreSet(BaseModel):
        score: int

    class IntermissionMinutesSet(BaseModel):
        minutes: int

    class ShowSetupSave(BaseModel):
        win_score: int
        intermission_minutes: int
        exclude_explicit: bool = False
        exclude_slow_dance: bool = False
        exclude_never_charted: bool = False
        allowed_genres: list[str] = []
        auto_final_round: bool = False
        rounds_estimate: int = 0  # computed client-side from the time-range slider
        show_name: str = ""       # saved show to run (drivers/show_library.py); "" = last played
        night: list[str] = []     # a night (2026-12-03): shows to play in a row, show_name first

    class ShowSchedule(ShowSetupSave):
        target_epoch: float

    class DmxHoldSet(BaseModel):
        enabled: bool | None = None
        override_color: bool | None = None
        color_index: int | None = None
        brightness: int | None = None  # percent, 0-100

    class OverlayHold(BaseModel):
        active: bool

    class SiMove(BaseModel):
        direction: int  # -1 left, 0 stop, 1 right

    class PlayerJoin(BaseModel):
        initials: str | None = None      # older phones; the team name now
        name: str | None = None
        emoji: str | None = None
        avatar_color: str | None = None

    class PlayerRename(BaseModel):
        player_id: str
        initials: str | None = None
        name: str | None = None

    class PlayerAvatarSet(BaseModel):
        player_id: str
        avatar_color: str | None = None
        emoji: str | None = None

    class PlayerSelect(BaseModel):
        player_id: str
        index: int

    class PlayerLock(BaseModel):
        player_id: str
        index: int | None = None     # pick + lock in one request (play.html, 2026-10-18)
        round_id: int | None = None  # the question the phone was looking at

    class JoystickBind(BaseModel):
        action_id: str
        button: int

    class JoystickUnbind(BaseModel):
        action_id: str

    class JoystickProfileName(BaseModel):
        name: str

    class JoystickComboCreate(BaseModel):
        label: str = ""
        buttons: list[int]
        hold_seconds: float = 1.0
        fires: str
        modes: list[str] | None = None

    class JoystickComboDelete(BaseModel):
        combo_id: str

    class JoystickComboRebind(BaseModel):
        combo_id: str
        buttons: list[int]
        hold_seconds: float | None = None

    class JoystickCpuTempTrigger(BaseModel):
        buttons: list[int]

    @app.get("/")
    def index():
        return FileResponse(_INDEX_HTML_PATH)

    @app.get("/library")
    def library_page():
        # Full-size Music Library / File Manager page (2026-08-12) -- the
        # compact version used to live inline on the main remote page;
        # moved out to its own page (reached via the hamburger menu) once
        # it grew a Cue button and a "currently cued" indicator on top of
        # search/upload/delete.
        return FileResponse(_LIBRARY_HTML_PATH)

    @app.get("/questions")
    def questions_page():
        # Question audit (2026-10-10): every song's trivia questions with an
        # audit stage (red/amber/lime/green), editor, AI audit + generation
        # jobs with progress. Backend: drivers/question_audit.py.
        return FileResponse(_QUESTIONS_HTML_PATH)

    @app.get("/medley-edit")
    def medley_edit_page():
        # Per-track medley clip editor (2026-10-01): pick a track's In/Out on a
        # waveform, quantize to the beat grid, preview locally, save. Opened
        # from the File Manager's Medley column.
        return FileResponse(_MEDLEY_EDIT_HTML_PATH)

    @app.get("/listen.js")
    def listen_js():
        return FileResponse(os.path.join(_STATIC_DIR, "listen.js"), media_type="text/javascript")

    @app.get("/api/remote/question")
    def remote_question():
        """The remote's leaderboard header (2026-11-25): the question being asked, how many teams have
        locked in, and the right answer with its story -- from the moment it is asked (2026-11-30; host
        only, behind the admin login). "reveal" still says whether the round is answered."""
        now = time.time()
        ff = _ff_question()
        if ff is not None:
            # Fastest Finger (2026-11-26): its true/false statements used to leave the last standard
            # question up, greyed out. Answer shown once every team is in, or the clip is over.
            teams = [pid for pid, p in state.quiz_players.items() if not p.get("idle") or pid in ff["answers"]]
            n_in = sum(1 for pid in teams if pid in ff["answers"])
            reveal = (not ff["open"]) or (bool(teams) and n_in == len(teams))
            all_right = bool(reveal and len(teams) >= 2 and n_in == len(teams)
                             and all(ff["answers"][pid] == ff["is_true"] for pid in teams))
            label = f"Fastest Finger{'' if ff['idx'] is None else ' #' + str(ff['idx'] + 1)}"
            return {"ok": True, "active": True, "round_id": f"ff-{ff['qid']}", "progress": _question_progress(),
                    "kind": "ff", "label": label,
                    "question": f"This is {ff['shown']}", "choices": ["TRUE", "FALSE"],
                    "all_right": all_right, "locked": n_in, "teams": len(teams), "reveal": reveal,
                    "left_s": round(ff.get("left", 0.0), 1), "total_s": round(ff.get("total", 0.0), 1), "info": "",
                    "answer": "TRUE" if ff["is_true"] else "FALSE",
                    "correction": "" if ff["is_true"] else f"It's {ff['real']}."}
        just_graded = state.quiz_locked and (now - state.quiz_graded_at) < config.QUIZ_TF_CORRECTION_HOLD_SECONDS
        active = bool(state.factoid_choices) and (not state.quiz_locked or just_graded)
        if not active:
            return {"ok": True, "active": False}
        teams = [p for p in state.quiz_players.values() if not p.get("idle") or p.get("locked")]
        locked = sum(1 for p in teams if p.get("locked"))
        reveal = bool(state.quiz_locked or (teams and locked == len(teams)))
        q, ch = _phone_active_text()
        ci = state.factoid_correct_index
        # Everyone got it right (2026-11-26): every team in play locked in the right answer (2+ teams).
        all_right = bool(reveal and len(teams) >= 2 and 0 <= ci < len(ch)
                         and all(p.get("locked") and p.get("selected_index") == ci for p in teams))
        return {"ok": True, "active": True, "round_id": state.quiz_round_id, "question": q, "choices": ch,
                "progress": _question_progress(),
                "all_right": all_right,
                "locked": locked, "teams": len(teams), "reveal": reveal,
                "left_s": (0.0 if state.quiz_locked else round(max(0.0, state.round_deadline_at - now), 1)),
                "total_s": state.round_timeout_seconds, "info": _host_info(),
                "answer": (ch[ci] if 0 <= ci < len(ch) else ""),
                "correction": _reveal_correction()}

    @app.get("/failover.js")
    def failover_js():
        return FileResponse(os.path.join(_STATIC_DIR, "failover.js"), media_type="text/javascript")

    # Team emoji picker (2026-11-29): emoji-picker-element + its emoji data, kept here (web/static/emoji,
    # Apache-2.0) so /play never depends on an outside site. Open to guests (web/remote_auth.py).
    @app.get("/emoji/{name}")
    def emoji_file(name: str):
        types = {"js": "text/javascript", "json": "application/json"}
        ext = name.rsplit(".", 1)[-1]
        path = os.path.join(_STATIC_DIR, "emoji", name)
        if ext not in types or not all(ch.isalnum() or ch in "._-" for ch in name) or ".." in name \
                or not os.path.isfile(path):
            return JSONResponse({"ok": False}, status_code=404)
        return FileResponse(path, media_type=types[ext], headers={"Cache-Control": "public, max-age=86400"})

    # Artwork (2026-11-12): logo, app icon and the mascot avatar sprite strips in
    # web/static/art. Open to guests (web/remote_auth.py) -- /play draws with them.
    @app.get("/art/{name}")
    def art_file(name: str):
        ok = (name.rsplit(".", 1)[-1] in ("webp", "png", "svg")
              and all(ch.isalnum() or ch in "._-" for ch in name) and ".." not in name)
        path = os.path.join(_STATIC_DIR, "art", name)
        if not ok or not os.path.isfile(path):
            return JSONResponse({"ok": False}, status_code=404)
        return FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})

    # The round winner's phone plays bigWin.wav (2026-11-21, play.html::playWinSound). Under
    # /api/player/ so guests can fetch it (web/remote_auth.py).
    @app.get("/api/player/sfx/bigwin")
    def player_sfx_bigwin():
        path = config.resource_path("audio", "sound_effects", "bigWin.wav")
        if not os.path.isfile(path):
            return JSONResponse({"ok": False}, status_code=404)
        return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/setup")
    def setup_page():
        # Trivia Night show flow (2026-08-13): pre-show configuration --
        # crowd-matching tags, points per round, intermission length, the
        # contracted-time planning slider, Auto Final Round, and the
        # Start Game / Start Game at [time] buttons. See
        # drivers/show_engine.py for the phase machine this drives.
        return FileResponse(_SETUP_HTML_PATH)

    @app.get("/countdown")
    def countdown_page():
        # "Start Game at [time]" lands here: a live "Game Start in H:MM:SS"
        # countdown with ABORT (back to Setup) and Start Now.
        return FileResponse(_COUNTDOWN_HTML_PATH)

    @app.get("/joyassign")
    def joyassign_page():
        # Joystick button/combo remapping (2026-08-20) -- see
        # drivers/joystick_bindings.py for the backing data model.
        return FileResponse(_JOYASSIGN_HTML_PATH)

    # ------------------------------------------
    # MULTIPLAYER QR QUIZ (2026-08-09)
    # ------------------------------------------
    # /play is the guest-facing page: sign up with 3-letter initials, then
    # answer/lock questions from a phone. It's a completely separate surface
    # from / (the operator's remote) -- no auth beyond "you're on the venue
    # LAN and scanned the QR", matching a party's actual trust model.
    @app.get("/play")
    def play_page():
        return FileResponse(_PLAY_HTML_PATH)

    @app.get("/api/demo/links")
    def demo_links():
        # The demo laptop's board (graphics/rig_view.py, 2026-12-02): where its QR code and admin line point
        from web.net_info import get_admin_url
        return {"ok": True, "play": get_play_url(), "admin": get_admin_url()}

    @app.post("/api/demo/space")
    def demo_space():
        # The demo laptop's spacebar (graphics/rig_view.py, 2026-12-02): whatever comes next --
        # the intro moves on, an intermission ends (START NEXT ROUND), else the next song.
        if state.show_phase == "intro":
            show_engine.skip_intro()
            return {"ok": True, "did": "intro"}
        if state.show_phase != "live" or state.show_background:
            return {"ok": False, "did": ""}
        if state.intermission_active:
            from drivers import win_sequence_engine
            win_sequence_engine._end_intermission("operator")
            return {"ok": True, "did": "intermission"}
        if state.win_sequence_active:
            return {"ok": False, "did": ""}      # a round's winner celebration: let it finish
        transport_next()
        return {"ok": True, "did": "next song"}

    @app.post("/api/demo/key")
    def demo_key(k: str = ""):
        # The demo laptop's arrow keys + spacebar (graphics/rig_view.py, 2026-12-08). In the panel menu:
        # left = green, right = red, space = blue (START). During a show: space = whatever comes next
        # (/api/demo/space), an arrow moves the intro on.
        if state.show_phase == "setup":
            color = {"left": "green", "right": "red", "space": "blue"}.get(k)
            if not color:
                return {"ok": False, "did": ""}
            from drivers import panel_menu
            panel_menu.key_press(color)
            return {"ok": True, "did": f"menu {color}"}
        if k == "space":
            return demo_space()
        if state.show_phase == "intro":
            show_engine.skip_intro()
            return {"ok": True, "did": "intro"}
        return {"ok": False, "did": ""}

    @app.get("/api/quiz/qr")
    def quiz_qr():
        # Renders fresh per request rather than caching -- this is hit
        # rarely (once per phone that scans it) and get_play_url() is cheap,
        # so there's no reason to risk serving a stale IP after a Wi-Fi
        # reconnect the way overlay_panel.py's cached copy has to guard
        # against. Prefers the static non-WiFi redirector URL if configured
        # (config.TUNNEL_REDIRECT_PLAY_URL, see drivers/tunnel_engine.py),
        # falling back to the plain LAN-IP URL otherwise.
        if qrcode is None:
            return Response(status_code=503, content=b"qrcode package not installed")
        url = get_play_url()
        img = qrcode.make(url).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png")

    @app.post("/api/player/join")
    def player_join(body: PlayerJoin, request: Request):
        name, initials = player_profile.make_names(body.name if body.name is not None else body.initials)
        # The ring colour is handed out round-robin; the emoji is the player's own pick.
        avatar_color = (body.avatar_color if body.avatar_color in state.AVATAR_COLORS
                        else state.AVATAR_COLORS[len(state.quiz_players) % len(state.AVATAR_COLORS)])
        emoji = player_profile.clean_emoji(body.emoji)
        is_bot = "phone-bot" in (request.headers.get("user-agent") or "")   # tools/phone_bots.py
        if is_bot:
            # 2026-11-26: after an app restart + show resume, a bot (which drops its id the moment the show
            # doesn't know it) signed up again next to its own restored team -- duplicate teams. A bot
            # joining under the name of a bot team nobody is playing hands that team back.
            now = time.time()
            for pid, p in state.quiz_players.items():
                if ((p.get("name") or "").casefold() == name.casefold()
                        and (p.get("bot") or not p.get("last_seen"))
                        and now - (p.get("last_seen") or 0) > 15):
                    p["last_seen"], p["bot"] = now, True
                    print(f"[MULTIPLAYER QUIZ] Bot '{name}' is back on its own team ({p.get('score', 0)} pts).")
                    return {"ok": True, "player_id": pid, "name": p.get("name"), "initials": p.get("initials"),
                            "emoji": p.get("emoji"), "avatar_color": p.get("avatar_color")}
        player_id = uuid.uuid4().hex
        state.quiz_players[player_id] = {
            "name": name, "initials": initials, "emoji": emoji,
            "selected_index": -1, "locked": False, "score": 0,
            "avatar_color": avatar_color, "streak": 0, "best_streak": 0,
            "correct": 0, "asked": 0, "last_points": 0, "last_seen": time.time(),
            "bot": is_bot,
        }
        print(f"[MULTIPLAYER QUIZ] '{name}' {emoji} joined ({len(state.quiz_players)} teams signed up).")
        return {"ok": True, "player_id": player_id, "name": name, "initials": initials,
                "emoji": emoji, "avatar_color": avatar_color}

    @app.get("/api/audio/stream")
    async def audio_stream(request: Request):
        """Backs the normally-unchecked "Listen to the show" toggle
        (web/static/play.html): live-streams whatever's actually coming out
        of the Pi's speakers to the requesting phone as MP3.

        Async, with an explicit request.is_disconnected() poll -- NOT a
        plain blocking `q.get()` loop in a sync generator (tried first,
        2026-08-17): a sync generator can only be interrupted at a `yield`,
        never while a worker thread is blocked inside a queue.get() call
        underneath one, so Starlette's disconnect handling had no way to
        reach in and stop it -- confirmed live: the shared ffmpeg encoder
        (drivers/audio_stream_bridge.py) kept running well after the test
        client disconnected, which would orphan one ffmpeg process per
        phone that closes the tab instead of unchecking the toggle. The
        1s q.get(timeout=...) here bounds how long that can ever linger,
        and is_disconnected() is what actually ends it promptly.

        ICY metadata (2026-08-19): a car stereo, VLC, or any other client
        that wants "Now Playing" text sends the request header
        `Icy-MetaData: 1` -- classic Shoutcast/Icecast protocol, unrelated
        to and much older than HTTP's own header casing (all lowercase
        here since Starlette normalizes for lookup regardless of how the
        client actually cased it). Opting in gets an `icy-metaint` response
        header (bytes of MP3 between metadata blocks) and, at exactly that
        interval, a length-prefixed `StreamTitle='Artist - Title';` block
        spliced into the byte stream itself -- the receiving player knows
        to strip these back out before feeding the rest to its MP3 decoder.
        A plain browser/play.html request never sends that header, so it
        gets the exact same raw passthrough as before -- zero behavior
        change for the existing listener toggle."""
        q = audio_stream_bridge.subscribe()
        if q is None:
            return JSONResponse(
                {"ok": False, "error": "Audio streaming isn't available on this rig."},
                status_code=503,
            )

        icy_enabled = request.headers.get("icy-metadata") == "1"

        async def gen():
            bytes_since_meta = 0
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        chunk = await asyncio.to_thread(q.get, timeout=1.0)
                    except queue.Empty:
                        continue
                    if chunk is None:
                        break

                    if not icy_enabled:
                        yield chunk
                        continue

                    # Splice in a metadata block every _ICY_METAINT bytes of
                    # AUDIO -- chunk boundaries from the encoder (_CHUNK_SIZE
                    # in drivers/audio_stream_bridge.py) don't line up with
                    # that interval, so this slices across them as needed.
                    pos = 0
                    while pos < len(chunk):
                        take = min(len(chunk) - pos, _ICY_METAINT - bytes_since_meta)
                        yield chunk[pos:pos + take]
                        pos += take
                        bytes_since_meta += take
                        if bytes_since_meta >= _ICY_METAINT:
                            yield _icy_metadata_block(_current_stream_title())
                            bytes_since_meta = 0
            finally:
                audio_stream_bridge.unsubscribe(q)

        headers = {}
        if icy_enabled:
            headers["icy-metaint"] = str(_ICY_METAINT)
            headers["icy-name"] = "Triviacade"
        return StreamingResponse(gen(), media_type="audio/mpeg", headers=headers)

    @app.get("/api/player/whoami")
    def player_whoami(player_id: str):
        # Player phones call this on page load with whatever player_id they
        # have saved in localStorage -- e.g. after a server restart that
        # player_id won't be in state.quiz_players any more, and the page
        # needs to know to fall back to the sign-up form instead of a
        # "playing" view that has nothing real behind it.
        player = state.quiz_players.get(player_id)
        if player is None:
            return {"ok": False}
        return {
            "ok": True, "initials": player["initials"], "score": player["score"],
            "name": player.get("name") or player["initials"],
            "emoji": player.get("emoji") or player_profile.DEFAULT_EMOJI,
            "avatar_color": player.get("avatar_color", state.AVATAR_COLORS[0]),
        }

    # --- Reclaim a team + host merge (2026-11-18) -------------------------------
    # A phone that lost its saved identity (the tunnel address changed, a tab was
    # closed) sees the teams nobody is using and can take one back. The id never
    # changes, so score, streak and history stay intact. Scores are not listed.
    def _away_seconds(p, now):
        ls = p.get("last_seen")
        return (now - ls) if ls else 1e9    # never seen since a restart/restore

    @app.get("/api/player/unclaimed")
    def player_unclaimed():
        now = time.time()
        teams = [{"player_id": pid, "name": p.get("name") or p.get("initials", "Team"),
                  "emoji": p.get("emoji") or player_profile.DEFAULT_EMOJI,
                  "avatar_color": p.get("avatar_color", state.AVATAR_COLORS[0])}
                 for pid, p in state.quiz_players.items()
                 if _away_seconds(p, now) >= config.RECLAIM_AWAY_SECONDS]
        teams.sort(key=lambda t: t["name"].lower())
        return {"ok": True, "teams": teams[:40]}

    class PlayerClaim(BaseModel):
        player_id: str

    @app.post("/api/player/claim")
    def player_claim(body: PlayerClaim):
        p = state.quiz_players.get(body.player_id)
        if p is None:
            return {"ok": False, "reason": "gone"}
        now = time.time()
        if _away_seconds(p, now) < config.RECLAIM_AWAY_SECONDS:
            return {"ok": False, "reason": "in use"}
        p["last_seen"] = now
        p["away"] = False
        print(f"[MULTIPLAYER QUIZ] '{p.get('name')}' reclaimed by a phone.")
        return {"ok": True, "player_id": body.player_id, "name": p.get("name") or p.get("initials"),
                "initials": p.get("initials", ""), "emoji": p.get("emoji") or player_profile.DEFAULT_EMOJI,
                "avatar_color": p.get("avatar_color", state.AVATAR_COLORS[0]), "score": p.get("score", 0)}

    @app.get("/api/tv/layout")
    def tv_layout():
        """The TV preview's frame layout (graphics/tv_live.py)."""
        from graphics import tv_live
        return dict(tv_live.layout(), ok=True)

    @app.get("/api/tv/frames")
    def tv_frames(since: int = -1):
        """The Remote page's TV preview (2026-11-28): every board frame newer than `since` (LED matrix
        bits, marquee bulbs, button lights -- graphics/tv_live.py), each stamped with when it was shown.
        The page fetches these in batches a few times a second and plays them back smoothly, delayed to
        line up with the audio stream. (A live stream of single frames came through the Cloudflare
        tunnel blank or at ~2 fps.)"""
        import base64
        from graphics import tv_live
        tv_live.watching()
        now, frames = tv_live.since(since)
        # Cliffhanger (2026-11-28): the TV shows the mountain, not the board -- the page draws it from the
        # same state graphics/rig_view.py uses (its times are wall clock: "wall" maps them onto "now").
        from drivers import cliffhanger_engine
        return {"ok": True, "now": now, "wall": time.time(), "cliff": cliffhanger_engine.view(),
                "frames": [[seq, round(t, 3), base64.b64encode(d).decode()] for seq, t, d in frames]}

    @app.get("/api/tv/art/{which}")
    def tv_art(which: str):
        """The Cliffhanger mountain / climber drawings (graphics/art) for the TV preview."""
        path = {"bg": config.CLIFF_ART_BG, "climber": config.CLIFF_ART_CLIMBER}.get(which)
        if not path or not os.path.isfile(path):
            return JSONResponse({"ok": False}, status_code=404)
        return FileResponse(path, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/api/tv/cliff-config")
    def tv_cliff_config():
        return {k: getattr(config, k) for k in (
            "CLIFF_RULER_ZERO", "CLIFF_RULER_STEP", "CLIFF_HEADROOM", "CLIFF_CLIMBER_OFFSET", "CLIFF_MARKS_PER_SPACE",
            "CLIFF_CAM_ZOOM", "CLIFF_CAM_EASE_SECONDS", "CLIFF_CAM_HOLD_SECONDS")} | {
            "CLIFF_CAM_CUT_OUT": bool(getattr(config, "CLIFF_CAM_CUT_OUT", False))}

    @app.get("/api/show/progress")
    def show_progress():
        from drivers import round_engine
        try:
            d = round_engine.progress()
        except Exception as e:
            d = {"ok": False, "reason": str(e)}
        # 2026-12-11: machine uptime under the Night line (operator estimates battery from it)
        try:
            with open("/proc/uptime") as f:
                d["uptime_s"] = int(float(f.read().split()[0]))
        except Exception:
            pass
        return d

    @app.get("/api/teams")
    def teams_list():
        now = time.time()
        rows = []
        verdicts = _live_verdicts()
        for pid, p in state.quiz_players.items():
            ls = p.get("last_seen")
            rows.append({"player_id": pid, "name": p.get("name") or p.get("initials", "Team"),
                         "emoji": p.get("emoji") or player_profile.DEFAULT_EMOJI,
                         "score": int(p.get("score", 0) or 0),
                         "tonight": int(state.show_cumulative_scores.get(pid, 0) or 0),
                         "away_seconds": (round(now - ls) if ls else None), "bot": bool(p.get("bot")),
                         # host-only (2026-11-26): green/red the moment this team answers the current question
                         "verdict": ({True: "right", False: "wrong"}.get(verdicts.get(pid)))})
        rows.sort(key=lambda r: -(r["score"] + r["tonight"]))
        return {"ok": True, "teams": rows}

    class TeamMerge(BaseModel):
        from_id: str
        into_id: str

    @app.post("/api/teams/merge")
    def teams_merge(body: TeamMerge):
        a, b = state.quiz_players.get(body.from_id), state.quiz_players.get(body.into_id)
        if a is None or b is None or body.from_id == body.into_id:
            return {"ok": False, "reason": "pick two different teams"}
        for k in ("score", "correct", "asked"):
            b[k] = int(b.get(k, 0) or 0) + int(a.get(k, 0) or 0)
        b["best_streak"] = max(int(b.get("best_streak", 0) or 0), int(a.get("best_streak", 0) or 0))
        b["streak"] = max(int(b.get("streak", 0) or 0), int(a.get("streak", 0) or 0))
        cs = state.show_cumulative_scores
        if body.from_id in cs:
            cs[body.into_id] = int(cs.get(body.into_id, 0) or 0) + int(cs.pop(body.from_id) or 0)
        name_a, name_b = a.get("name"), b.get("name")
        state.quiz_players.pop(body.from_id, None)
        print(f"[MULTIPLAYER QUIZ] Host merged '{name_a}' into '{name_b}'.")
        return {"ok": True, "into": name_b, "score": b["score"]}

    class TeamRemove(BaseModel):
        player_id: str

    @app.post("/api/bots/add")
    def bots_add():
        from drivers import bot_engine
        return bot_engine.add()

    @app.post("/api/bots/remove-all")
    def bots_remove_all():
        from drivers import bot_engine
        return bot_engine.remove_all()

    @app.post("/api/teams/remove")
    def teams_remove(body: TeamRemove):
        p = state.quiz_players.pop(body.player_id, None)
        state.show_cumulative_scores.pop(body.player_id, None)
        return {"ok": p is not None}

    @app.post("/api/player/rename")
    def player_rename(body: PlayerRename):
        # Changing initials is just a nicety (state.quiz_players is keyed by
        # player_id, not name) -- it can never affect the score already
        # earned under the old initials.
        player = state.quiz_players.get(body.player_id)
        if player is None:
            return {"ok": False}
        player["name"], player["initials"] = player_profile.make_names(
            body.name if body.name is not None else body.initials)
        return {"ok": True, "name": player["name"], "initials": player["initials"]}

    @app.post("/api/player/set-avatar")
    def player_set_avatar(body: PlayerAvatarSet):
        player = state.quiz_players.get(body.player_id)
        if player is None:
            return {"ok": False}
        if body.emoji is not None:
            player["emoji"] = player_profile.clean_emoji(body.emoji, player.get("emoji") or player_profile.DEFAULT_EMOJI)
        if body.avatar_color is not None:
            if body.avatar_color not in state.AVATAR_COLORS:
                return {"ok": False, "reason": "bad avatar_color"}
            player["avatar_color"] = body.avatar_color
        return {"ok": True, "avatar_color": player.get("avatar_color"), "emoji": player.get("emoji")}

    def _build_round_roster(admin=False):
        """Per-player LIVE status for the round-roster UI shown on both
        play.html (every phone) and index.html (operator) while a question
        is in progress -- single source of truth for
        /api/player/question and /api/gamepad/status so the two surfaces
        can never disagree (2026-08-16, replaces the earlier reaction-feed
        design, which only ever showed the post-grade reveal).

        Never reveals correctness while a round is still live -- only
        "thinking" (not locked in) vs "locked" (locked in, no result shown
        yet), matching player_question()'s existing rule that correct_index
        stays -1 until state.quiz_locked. Once graded, reuses the exact
        same just_graded reveal-hold window that already gates
        correct_index/correction so the roster clears in lockstep with the
        rest of the reveal, rather than a separately-tuned duration.

        Correctness comes from state.quiz_last_round_results (populated
        once per round by inputs/gamepad.py::_grade_multiplayer_round(),
        also read by graphics/matrix_canvas.py's physical-board scorecard)
        -- this function only reshapes that existing data, never re-grades.

        Iterates state.quiz_players in dict/join order -- deliberately NOT
        score-sorted like `leaderboard` below -- so cards hold a stable
        position turn to turn instead of reshuffling as scores change
        mid-glance.

        Deliberately does NOT gate on state.factoid_choices being non-empty
        (confirmed live, 2026-08-16: choices can already be cleared/rolled
        over to the next queued question the instant grading completes,
        well before the reveal-hold window expires -- factoid_choices'
        lifecycle isn't a reliable "is a round live or just-graded" signal
        the way state.quiz_locked/quiz_graded_at are). `live` and
        `just_graded` are each self-sufficient checks."""
        just_graded = state.quiz_locked and (time.time() - state.quiz_graded_at) < config.QUIZ_TF_CORRECTION_HOLD_SECONDS
        live = bool(state.factoid_choices) and not state.quiz_locked
        if not live and not just_graded:
            return []
        correctness_by_player = {r["player_id"]: r["correct"] for r in state.quiz_last_round_results}
        roster = []
        for player_id, player in state.quiz_players.items():
            if player.get("idle") and not player["locked"]:
                continue        # idle team (2026-11-23): not in the "who's answered" roster
            if live:
                status = "locked" if player["locked"] else "thinking"
                if admin and player["locked"] and state.factoid_correct_index >= 0:
                    # the host sees right/wrong as each team locks in (2026-11-26); phones never do
                    status = "correct" if player.get("selected_index") == state.factoid_correct_index else "incorrect"
            elif player_id in correctness_by_player:
                status = "correct" if correctness_by_player[player_id] else "incorrect"
            else:
                # Graded, but this player never locked in --
                # _grade_multiplayer_round() skips them entirely (not
                # counted as wrong), so give them a distinct neutral status
                # instead of silently vanishing from the roster.
                status = "no_answer"
            roster.append({
                "player_id": player_id, "initials": player["initials"],
                "name": player.get("name") or player["initials"],
                "emoji": player.get("emoji") or player_profile.DEFAULT_EMOJI,
                "avatar_color": player.get("avatar_color", state.AVATAR_COLORS[0]),
                "score": player["score"], "status": status,
                "streak": player.get("streak", 0),
            })
        return roster

    def _host_info():
        """The question's longer story, for the host only, as soon as it is asked. Not the "Who is this?" or
        price questions, whose "full" is empty or just repeats the question."""
        if state.factoid_category in ("identify_band", "price_game"):
            return ""
        info = (state.factoid_info or "").strip()
        return "" if info.lower() in (state.factoid_question.strip().lower(),
                                      (state.factoid_correction or "").strip().lower()) else info

    def _reveal_correction():
        """The explanation shown with the answer: the song itself for the
        "Who is this?" question, the correction for a True/False one."""
        if state.factoid_category == "identify_band":
            now_title, now_artist = deck_orchestrator.get_now_playing()
            return f"it's \"{now_title}\" by {now_artist}."
        if state.factoid_choices == ["True", "False"]:
            return state.factoid_correction
        return ""

    @app.get("/api/player/question")
    def player_question(player_id: str, rtt: float | None = None):
        from drivers import pitch_demo
        vid = pitch_demo.video_phone()
        player = state.quiz_players.get(player_id)
        if vid is not None:
            # Pitch Demo video clip (2026-12-17): every phone shows the clip's question, no timer. A joined
            # phone still counts as connected -- without this the network check saw "phones stopped
            # reaching the game" and blinked its warning on panel 2.
            if player is not None:
                player["last_seen"] = time.time()
                player["away"] = False
                if rtt is not None:
                    net_health_engine.record_rtt(player_id, rtt)
            return {"ok": True, "video": vid, "server_time": time.time()}
        if player is None:
            return {"ok": False}
        # Stamps "connected" for drivers/live_round_engine.py's auto-grade
        # check -- a player who's stopped polling (page closed, phone
        # locked) shouldn't block grading forever.
        player["last_seen"] = time.time()
        player["away"] = False
        if rtt is not None:
            net_health_engine.record_rtt(player_id, rtt)  # the phone's previous poll
        # Beta-Fix Feature Set item 2: a question is answerable the instant
        # the Mystery Band teaser arms it (drivers/mystery_band_engine.py::
        # _start_mystery(), which populates factoid_choices without
        # touching state.mode), not just once state.mode == MODE_GAME.
        # "Active" = loaded and either not yet graded, or graded within the
        # last reveal-hold window (2026-08-10 fix, two bugs in one spot):
        # (1) previously gated on state.mystery_active/mystery_resolved --
        # an independent ~10-13s reveal-blink animation on panels 1+2 that
        # used to silently end a client's "active" window (and stop
        # drivers/live_round_engine.py from monitoring the round at all)
        # long before the real 30/40s answer deadline, letting a correct-
        # but-still-pending answer go ungraded. (2) the fix for that then
        # dropped "active" the INSTANT quiz_locked flipped True, so the
        # client jumped straight to the waiting/leaderboard view without
        # ever showing the graded reveal (own pick + correct answer) at
        # all -- reusing the same hold the matrix display gives itself
        # (config.py) so a player actually gets to see the result.
        just_graded = state.quiz_locked and (time.time() - state.quiz_graded_at) < config.QUIZ_TF_CORRECTION_HOLD_SECONDS
        active = bool(state.factoid_choices) and (not state.quiz_locked or just_graded)
        # 0 once graded (2026-08-11 fix), not still counting down toward
        # round_deadline_at -- a round graded EARLY (e.g. everyone locked
        # in before time ran out) left the deadline in the future, so the
        # client's countdown bar kept visibly ticking during the reveal
        # instead of stopping the moment the round actually ended.
        remaining_seconds = max(0.0, state.round_deadline_at - time.time()) if (active and not state.quiz_locked) else 0.0
        # The mystery/identify question uses a longer timeout than the
        # standard one (config.MYSTERY_QUESTION_TIMEOUT_SECONDS) -- the
        # client needs the real total to draw an accurate countdown bar
        # percentage, not a hardcoded assumption (2026-08-10 fix).
        timeout_seconds = state.round_timeout_seconds if active else config.QUESTION_TIMEOUT_SECONDS

        win_message = ""
        winner_initials = ""
        winner_avatar_color = ""
        winner_emoji = ""
        if state.win_sequence_active:
            # Pulled out as their own fields (2026-08-16, QUIZCADE avatar
            # feature) so play.html's win-screen celebration avatar doesn't
            # need to string-parse win_message -- sent to EVERY client
            # during the win sequence, not just the winner's own, since the
            # celebration avatar shows for the whole room.
            winner = state.quiz_players.get(state.game_winner_player_id)
            winner_initials = (winner.get("name") or winner["initials"]) if winner else "???"
            winner_avatar_color = winner.get("avatar_color", state.AVATAR_COLORS[0]) if winner else ""
            winner_emoji = (winner.get("emoji") or player_profile.DEFAULT_EMOJI) if winner else ""
            if player_id == state.game_winner_player_id:
                win_message = "STAND UP! YOU WIN!"
            else:
                win_message = f"Congratulations to {winner_initials}, the winner!"

        # First-correct-answer bonus (mystery question only) -- shown once
        # graded, only to whoever earned it.
        bonus_message = (f"FIRST ONE RIGHT! +{config.FIRST_CORRECT_BONUS_POINTS} BONUS!"
                          if state.quiz_locked and player_id == state.round_bonus_player_id else "")

        # Post-win intermission (2026-08-11): overrides the normal waiting/
        # question view entirely on the client -- see play.html. Frozen
        # while the operator has it paused (2026-08-12) -- same shared
        # helper the LED countdown reads, so phones and the physical board
        # never disagree about how much time is left.
        intermission_remaining = win_sequence_engine.get_intermission_remaining_seconds(time.time())

        # correct_index is still only filled in once the round is graded
        # (state.quiz_locked); the phone's instant reveal at the deadline uses
        # `answer_index` below instead (2026-10-18: snappy answers -- the
        # user chose not to hide it, "if a hacker is amongst the crew I would
        # love to meet that person").
        correct_index = state.factoid_correct_index if state.quiz_locked else -1
        # T/F explanation text (item: "put the right answer on their
        # screens") -- same correction string the matrix already shows,
        # only revealed once graded. play.html phrases the lead-in
        # ("That's right..." vs "Actually...") based on whether THIS
        # player's own answer was correct.
        #
        # identify_band (the "Who is this?" Mystery Band question, choices
        # are artist names only) reuses the same field for the same reason:
        # once everyone's answered/timed out, reveal the actual song
        # (title, not just the artist already highlighted among the
        # choices) before the client falls through to the normal "waiting
        # for next song" view -- matches the reveal-then-resume sequence
        # graphics/matrix_canvas.py already runs on the physical board
        # (mystery_reveal blink of the real title/artist).
        correction = _reveal_correction() if state.quiz_locked else ""

        # Leaderboard for the "waiting for next question" view (item 18) --
        # top scorers, ranked descending, ties broken by join order.
        # player_id included so the client can bold its own row (item 28).
        # avatar_color (2026-08-16) lets the leaderboard show a swatch per row.
        ranked = sorted(
            ({"player_id": pid, "initials": p["initials"], "score": p["score"],
              "name": p.get("name") or p["initials"],
              "emoji": p.get("emoji") or player_profile.DEFAULT_EMOJI,
              "streak": p.get("streak", 0),
              "avatar_color": p.get("avatar_color", state.AVATAR_COLORS[0])}
             for pid, p in state.quiz_players.items() if not p.get("idle") or pid == player_id),
            key=lambda p: p["score"], reverse=True,
        )
        # My rank is by tonight's total (finished games + this one), like the recap.
        _totals = sorted(state.quiz_players, reverse=True,
                         key=lambda pid: state.show_cumulative_scores.get(pid, 0) + state.quiz_players[pid]["score"])
        my_rank = (_totals.index(player_id) + 1) if player_id in _totals else 0
        leaderboard = ranked[:8]
        _my_pos = next((i + 1 for i, p in enumerate(ranked) if p["player_id"] == player_id), 0)
        if _my_pos > 8:
            leaderboard = leaderboard[:7] + [dict(ranked[_my_pos - 1], rank=_my_pos)]  # always show me

        # "Waiting for the next song..." (mode DJ, no active round): give the
        # waiting screen something to do besides sit on the leaderboard --
        # show what's actually playing plus whatever quiz Q&A has already
        # been ASKED for it. Two separate spoiler risks here, both gated
        # below (2026-08-19 fix -- players were reading the answer before
        # the round ever ran):
        #   1. track_cache.json holds every question generated for this
        #      track, asked or not -- state.track_question_queue is what's
        #      LEFT to ask this playthrough, so anything still sitting in
        #      it hasn't been asked yet and must not be shown.
        #   2. Just naming the track is itself a spoiler for the Mystery
        #      Band "Who is this?" teaser (drivers/mystery_band_engine.py),
        #      which answers with this exact title/artist -- and that
        #      teaser doesn't arm the instant the track starts, it can sit
        #      pending for a few seconds (state.mystery_defer_until, while
        #      an announcement VO finishes) during which state.active is
        #      already False and this endpoint would otherwise happily
        #      print the answer. state.asked_artists is the same dedup set
        #      mystery_band_engine.check_new_track() itself consults to
        #      decide whether a teaser is even coming for this artist --
        #      reusing it here means we don't have to duplicate its
        #      pending/deferred logic, just defer to the same source of
        #      truth: not shown until either the teaser has actually fired
        #      (which marks the artist asked) or never will.
        now_playing_title = ""
        now_playing_artist = ""
        song_trivia = []
        _in_medley = state.medley_active
        if not active and state.mode != state.MODE_GAME and not _in_medley:
            title, artist = deck_orchestrator.get_now_playing()
            artist_key = str(artist).strip().lower()
            mystery_pending = bool(artist_key) and state.factoid_track_key not in state.mystery_asked_songs
            if not mystery_pending and factoid_engine._looks_like_real_track(title, artist):
                now_playing_title, now_playing_artist = title, artist
                unasked = {q.get("question") for q in state.track_question_queue}
                song_trivia = [
                    {"question": _phone_text(q)[0], "choices": _phone_text(q)[1],
                     "correct_index": q.get("correct_index", -1)}
                    for q in factoid_engine.track_engine.get_cached_questions(title, artist)
                    if q.get("question") and q.get("choices") and q.get("question") not in unasked
                ]

        live = active and not state.quiz_locked
        return {
            "ok": True,
            # Snappy answers (2026-10-18): the phone keeps its own clock in
            # step with server_time, counts down to deadline_at itself and
            # shows right/wrong (answer_index, reveal_text) the instant it
            # hits zero; my_first = this phone already won the first-right
            # bonus (decided when its lock arrived). The Pi stays the judge:
            # locked_globally/correct_index/score correct the phone if needed.
            "server_time": time.time(),
            "deadline_at": state.round_deadline_at if live else 0.0,
            "answer_index": state.factoid_correct_index if active else -1,
            "reveal_text": _reveal_correction() if active else "",
            "bonus_round": active and state.factoid_category == "identify_band",
            # the show's practice question (2026-12-03): no points; the phone says so with the answer
            "practice": active and state.factoid_category == "practice",
            "practice_message": config.PRACTICE_MESSAGE,
            "my_first": player_id_is_first(player_id),
            "listen_enabled": state.listen_enabled,
            "round_id": state.quiz_round_id,
            # Lets play.html distinguish "waiting between queued questions
            # for this song" (still MODE_GAME) from "the round's fully over,
            # back spinning music" (MODE_DJ) so the waiting view can read
            # "next question" vs "next song" accordingly.
            "mode": "GAME" if state.mode == state.MODE_GAME else "DJ",
            "active": active,
            "locked_globally": state.quiz_locked,
            "question": _phone_active_text()[0] if active else "",
            "choices": _phone_active_text()[1] if active else [],
            "selected_index": player["selected_index"],
            "locked": player["locked"],
            "correct_index": correct_index,
            "correction": correction,
            "win_message": win_message,
            # this phone's team won the round: play bigWin.wav once (key = which round)
            "you_won": bool(win_message) and player_id == state.game_winner_player_id,
            "win_key": f"{state.show_session_id}-{len(state.round_results)}" if win_message else "",
            "winner_initials": winner_initials,
            "winner_avatar_color": winner_avatar_color,
            "winner_emoji": winner_emoji,
            "bonus_message": bonus_message,
            "avatar_color": player.get("avatar_color", state.AVATAR_COLORS[0]),
            "name": player.get("name") or player["initials"],
            "emoji": player.get("emoji") or player_profile.DEFAULT_EMOJI,
            "streak": player.get("streak", 0),
            "streak_lost": player.get("streak_lost", 0) if state.quiz_locked else 0,
            "my_points": player.get("last_points", 0) if state.quiz_locked else 0,
            "points_min": player_profile.points_range(player_profile.round_multiplier())[0],
            "points_max": player_profile.points_range(player_profile.round_multiplier())[1],
            "first_bonus": config.FIRST_CORRECT_BONUS_POINTS,
            "category": category_round_engine.public_view(),
            "lobby_poll": _lobby_poll_view(player_id),
            "social_handle": config.SOCIAL_HANDLE,
            "my_rank": my_rank, "team_count": len(state.quiz_players),
            # idle teams (2026-11-23): "Still playing?" after N misses in a row; idle after one more
            "still_prompt": player.get("missed", 0) >= config.IDLE_PROMPT_AFTER_MISSES, "idle": bool(player.get("idle")),
            "questions_asked": len(state.quiz_history),
            "show_final": _night_final(),
            "session_id": state.show_session_id,
            "my_correct": player.get("correct", 0), "my_asked": player.get("asked", 0),
            "round_roster": _build_round_roster(),
            "intermission_active": state.intermission_active,
            "intermission_remaining_seconds": intermission_remaining,
            "intermission_finishing": bool(state.intermission_active and state.intermission_finishing),
            "last_round_board": (state.last_round_board[:10] if state.intermission_active else []),
            "night_board": (_night_board() if state.intermission_active and not state.night_break else []),
            "night": show_engine.night_view(),
            "last_round_number": state.last_round_number,
            "last_round_reason": state.last_round_reason,
            "solo": _solo_view(),
            "price_round": _price_round_card(),
            "round_name": state.round_name,
            "round_number": state.round_index + 1,
            "score": player["score"],
            "remaining_seconds": remaining_seconds,
            "timeout_seconds": timeout_seconds,
            "leaderboard": leaderboard,
            "win_score": state.game_win_score,
            "medley": medley_game.player_view(player_id) if state.medley_active or state.medley_results else None,
            "now_playing_title": now_playing_title,
            "now_playing_artist": now_playing_artist,
            "song_trivia": song_trivia,
        }

    @app.get("/api/player/recap")
    def player_recap(player_id: str):
        """The night so far for one team: its tally, its rank, and every graded
        question with what it picked and what was right ("View answers")."""
        player = state.quiz_players.get(player_id)
        if player is None:
            return {"ok": False}
        # Tonight's total = every finished game round plus the one in progress
        # (the live score resets after each win; show_cumulative_scores keeps them).
        def _total(pid, p):
            return state.show_cumulative_scores.get(pid, 0) + p["score"]
        ranked = sorted(state.quiz_players.items(), key=lambda kv: _total(*kv), reverse=True)
        rank = next((i + 1 for i, (pid, _) in enumerate(ranked) if pid == player_id), 0)
        answers = []
        for h in state.quiz_history:
            pick = h["picks"].get(player_id)
            choices = h["choices"]
            ci = h["correct_index"]
            answers.append({
                "n": h["n"], "question": h["question"], "category": h.get("category", ""),
                "correct": choices[ci] if 0 <= ci < len(choices) else "",
                "info": h.get("info", ""),
                "yours": (choices[pick] if pick is not None and 0 <= pick < len(choices) else None),
                "right": pick is not None and pick == ci,
            })
        asked = len(state.quiz_history)
        right = sum(1 for a in answers if a["right"])
        return {
            "ok": True, "score": _total(player_id, player), "rank": rank, "teams": len(ranked),
            "asked": asked, "correct": right,
            "percent": round(100.0 * right / asked) if asked else 0,
            "best_streak": player.get("best_streak", 0), "streak": player.get("streak", 0),
            "final": _night_final(),
            # permanent triviacade.com copy of tonight's results, once it's uploaded
            "link": results_archive.site_link(state.show_session_id) if _night_final() else "",
            "my_link": results_archive.site_link(state.show_session_id, player_id) if _night_final() else "",
            "board": [{"rank": i + 1, "name": p.get("name") or p["initials"],
                       "emoji": p.get("emoji") or player_profile.DEFAULT_EMOJI,
                       "score": _total(pid, p), "me": pid == player_id}
                      for i, (pid, p) in enumerate(ranked[:20])],
            "answers": answers,
        }

    @app.get("/api/results/{session_id}")
    def results_for_session(session_id: str, player_id: str = ""):
        """A finished night's frozen results (drivers/results_archive.py): the
        public board for anyone with the link, plus the caller's own answers."""
        from drivers import results_archive
        view = results_archive.public_view(session_id, player_id)
        if view is None:
            return {"ok": False}
        return view

    # --- Lobby poll (2026-11-17): stateless rotation, votes kept in memory ---
    _poll_votes = {}   # bucket -> {player_id: option index}
    _poll_t0 = time.time()

    def _poll_entry(b):
        """The poll for slot b: every poll once in list order, then only the
        ones not marked "once" (a third tuple item of True) keep rotating."""
        polls = config.LOBBY_POLLS
        if b < len(polls):
            e = polls[b]
        else:
            rest = [p for p in polls if not (len(p) > 2 and p[2])]
            if not rest:
                return None
            e = rest[(b - len(polls)) % len(rest)]
        return e[0], e[1]

    def _poll_bucket():
        n = len(config.LOBBY_POLLS)
        if not n:
            return None
        b = int((time.time() - _poll_t0) // (config.LOBBY_POLL_MINUTES * 60))
        for old in [k for k in _poll_votes if k < b - 2]:
            _poll_votes.pop(old, None)
        return b

    def _lobby_poll_view(pid):
        b = _poll_bucket()
        if b is None:
            return None
        e = _poll_entry(b)
        if e is None:
            return None
        q, opts = e
        votes = _poll_votes.get(b, {})
        counts = [0] * len(opts)
        for v in votes.values():
            if 0 <= v < len(opts):
                counts[v] += 1
        return {"id": b, "question": q, "options": opts, "counts": counts, "mine": votes.get(pid, -1)}

    class PollVote(BaseModel):
        player_id: str
        poll_id: int
        index: int

    @app.post("/api/player/poll-vote")
    def player_poll_vote(body: PollVote):
        if body.player_id not in state.quiz_players or body.poll_id != _poll_bucket():
            return {"ok": False}
        e = _poll_entry(body.poll_id)
        if e is None:
            return {"ok": False}
        q, opts = e
        if not (0 <= body.index < len(opts)):
            return {"ok": False}
        _poll_votes.setdefault(body.poll_id, {})[body.player_id] = body.index
        # 2026-12-13: kept for good on the admin page -- one vote per name, bots never count
        player = state.quiz_players.get(body.player_id) or {}
        if not player.get("bot"):
            from drivers import poll_stats
            poll_stats.record(q, opts[body.index], player.get("name") or player.get("initials"))
        return {"ok": True}

    @app.get("/api/polls/stats")
    def polls_stats():
        """Admin page Lobby polls card (drivers/poll_stats.py): every poll's results so far."""
        from drivers import poll_stats
        b = _poll_bucket()
        e = _poll_entry(b) if b is not None else None
        return {"ok": True, "polls": poll_stats.summary(), "showing": e[0] if e else ""}

    @app.post("/api/player/select")
    def player_select(body: PlayerSelect):
        player = state.quiz_players.get(body.player_id)
        if player is None:
            return {"ok": False}
        if player["locked"] or state.quiz_locked:
            return {"ok": False, "reason": "already locked"}
        if not (0 <= body.index < len(state.factoid_choices)):
            return {"ok": False, "reason": "bad index"}
        player["selected_index"] = body.index
        _wake_team(player)
        if not state.round_first_answer_at:
            # First answer of this round -- panels 3-6 flip from the
            # teaser/idle content to showing the 4 answer options
            # (graphics/matrix_canvas.py).
            state.round_first_answer_at = time.time()
        return {"ok": True}

    class PlayerMedleyAnswer(BaseModel):
        player_id: str
        qid: int | None = None
        answer: bool          # True = "yes, this is that artist"

    @app.post("/api/player/medley-answer")
    def player_medley_answer(body: PlayerMedleyAnswer):
        """Dance Medley game: one tap answers (and locks) TRUE/FALSE."""
        return medley_game.answer_player(body.player_id, body.qid, body.answer)

    @app.post("/api/medley/game")
    def medley_game_toggle():
        """Operator switch for the medley game (the master suppress-questions
        flag still wins: with it set there is no game at all)."""
        state.medley_game_enabled = not state.medley_game_enabled
        return {"ok": True, "game_switch": state.medley_game_enabled, "game_on": medley_game.enabled()}

    @app.post("/api/player/lock")
    def player_lock(body: PlayerLock):
        player = state.quiz_players.get(body.player_id)
        if player is None:
            return {"ok": False}
        if body.round_id is not None and body.round_id != state.quiz_round_id:
            return {"ok": False, "reason": "stale"}
        if player["locked"]:
            # A retry of a lock that already landed: same answer as before.
            return {"ok": True, "first": player_id_is_first(body.player_id)}
        if state.quiz_locked or not state.factoid_choices:
            return {"ok": False, "reason": "too late"}
        if body.index is not None:
            if not (0 <= body.index < len(state.factoid_choices)):
                return {"ok": False, "reason": "bad index"}
            player["selected_index"] = body.index
            if not state.round_first_answer_at:
                state.round_first_answer_at = time.time()
        if player["selected_index"] < 0:
            return {"ok": False, "reason": "no selection"}
        player["locked"] = True
        _wake_team(player)
        # Timestamp of THIS lock -- inputs/gamepad.py::_grade_multiplayer_round()
        # uses this to find who answered the mystery question first (bonus
        # point), not just who's correct.
        player["locked_at"] = time.time()
        # First right answer: final the moment it arrives (nothing arriving
        # later can beat it), so the winner's phone hears now and can show
        # the bonus right at the reveal.
        from drivers import round_engine
        if (round_engine.first_bonus_on(state.factoid_category) and not state.round_first_correct_pid
                and player["selected_index"] == state.factoid_correct_index):
            state.round_first_correct_pid = body.player_id
        return {"ok": True, "first": player_id_is_first(body.player_id)}

    def _wake_team(player):
        """Any answer, or YES on "Still playing?", brings an idle team back (2026-11-23)."""
        if player.get("idle"):
            print(f"[MULTIPLAYER QUIZ] '{player.get('name') or player.get('initials')}' is back.")
        player["missed"] = 0
        player["idle"] = False

    class PlayerId(BaseModel):
        player_id: str

    @app.post("/api/player/still-here")
    def player_still_here(body: PlayerId):
        player = state.quiz_players.get(body.player_id)
        if player is None:
            return {"ok": False}
        _wake_team(player)
        return {"ok": True}

    def player_id_is_first(player_id):
        return bool(player_id) and player_id == state.round_first_correct_pid

    @app.post("/api/player/away")
    def player_away(player_id: str):
        """play.html going to the background (screen locked, app switched):
        a quiet phone that said so first isn't counted as network lag
        (drivers/net_health_engine.py). Cleared by its next poll."""
        player = state.quiz_players.get(player_id)
        if player is not None:
            player["away"] = True
        return {"ok": True}

    @app.get("/api/now-playing")
    def now_playing():
        if state.active_deck == 1:
            title, artist = state.deck1_track
            status = _track_status(state.deck1_confident, state.deck1_track_source)
        else:
            title, artist = state.deck2_track
            status = _track_status(state.deck2_confident, state.deck2_track_source)
        # Show-curation tags for whatever's actually playing (2026-08-12,
        # replaces the CACHED/FRESH/UNAVAILABLE badge in the Now Playing
        # card) -- empty title means nothing's confidently identified yet,
        # so there's no sensible track_key to look up.
        metadata = _serialize_metadata(sanitize_track_key(title, artist)) if title else None
        return {
            "title": title, "artist": artist, "status": status, "active_deck": state.active_deck,
            "metadata": metadata,
        }

    @app.post("/api/library/rescan")
    def library_rescan():
        # "Rescan Library" button: re-reads config.MUSIC_DIR from disk (new
        # uploads, deletions) without restarting the app.
        tracks = music_library.scan()
        return {"ok": True, "track_count": len(tracks)}

    def _serialize_metadata(track_key):
        entry = music_metadata_engine.get_metadata_for(track_key)
        if entry is None:
            entry = {"explicit": None, "slow_dance": None, "never_charted": None,
                      "decade": "", "genre": "", "energy_rank": None, "tagged_at": ""}
        entry = dict(entry)
        entry["complete"] = music_metadata_engine.is_complete(entry)
        return entry

    def _serialize_light_prefs(track_key):
        # Separate from _serialize_metadata()/music_metadata_engine on
        # purpose -- per-song DJ-look choices (light_prefs.csv) and show-
        # curation tags (music_metadata.csv) are genuinely different
        # storage engines, kept as sibling keys in the API response rather
        # than merged into one blob. -1 (light_prefs_engine.NO_LOOK) means
        # "nothing saved for this fixture type on this track."
        prefs = light_prefs_engine.get_prefs_for(track_key) or {}
        no_look = light_prefs_engine.NO_LOOK
        return {
            "dmx_color_index": prefs.get("dmx_color_index", no_look),
            "dmx_theme_index": prefs.get("dmx_theme_index", no_look),
            "marquee_color_index": prefs.get("marquee_color_index", no_look),
            "marquee_theme_index": prefs.get("marquee_theme_index", no_look),
            "accent_color_index": prefs.get("accent_color_index", no_look),
            "accent_theme_index": prefs.get("accent_theme_index", no_look),
            "accent_preset_id": prefs.get("accent_preset_id", no_look),
            "accent_preset_color_index": prefs.get("accent_preset_color_index", no_look),
            "accent_palette_index": prefs.get("accent_palette_index", no_look),
            "accent_speed": prefs.get("accent_speed", no_look),
            "accent_brightness": prefs.get("accent_brightness", no_look),
        }

    @app.get("/api/library/tracks")
    def library_tracks(q: str = ""):
        """Library tab track list -- optional `q` does a case-insensitive
        substring match against title+artist, so the operator can find a
        track in a 400+ song library without scrolling. `filename` (the
        basename inside config.MUSIC_DIR, never a full path) is what
        /api/library/delete and /api/library/cue take -- the client never
        needs to know or send a filesystem path.
        `cued_filename` (top-level, may be None) is whichever track is
        currently set to play next via the Cue button, so the client can
        highlight that one row without a separate poll.
        `metadata` (per track) is the show-curation tagging state --
        booleans/strings may be null/empty if untagged, `complete` tells
        the client whether this row still needs the Tag Library pass."""
        needle = q.strip().lower()
        cued_track = deck_orchestrator.get_cued_track()
        cued_filename = os.path.basename(cued_track["path"]) if cued_track else None
        out = []
        try:
            from drivers import medley_engine
            pool = medley_engine.pool_report()
        except Exception as e:
            print(f"[LIBRARY] medley pool report failed: {e}")
            pool = {}
        saved_clips = track_record.clips()
        for t in music_library.all_tracks():
            title, artist = t["title"], t["artist"]
            if needle and needle not in title.lower() and needle not in artist.lower():
                continue
            track_key = sanitize_track_key(title, artist)
            fname = os.path.basename(t["path"])
            st = track_record.stats_for(fname)
            clip = saved_clips.get(fname)
            out.append({
                "filename": fname,
                "title": title,
                "artist": artist,
                "duration": t["duration"],
                "metadata": _serialize_metadata(track_key),
                "light_prefs": _serialize_light_prefs(track_key),
                "medley": pool.get(fname) or {"state": "off", "reason": "unknown", "included": False, "excluded": False},
                "clip": clip,
                "last_played": st.get("last_played"),
                "last_edited": st.get("last_edited"),
                "date_added": (music_metadata_engine.get_metadata_for(track_key) or {}).get("date_added") or "",
            })
        out.sort(key=lambda t: (t["artist"].lower(), t["title"].lower()))
        return {
            "ok": True, "tracks": out, "total": len(music_library.all_tracks()),
            "cued_filename": cued_filename,
            "genres": config.MUSIC_GENRES,
        }

    class MetadataSet(BaseModel):
        filename: str
        explicit: bool | None = None
        slow_dance: bool | None = None
        never_charted: bool | None = None
        decade: str | None = None
        genre: str | None = None
        energy_rank: int | None = None

    @app.post("/api/library/metadata")
    def library_metadata_set(body: MetadataSet):
        """File Manager's per-track tag editor: manual correction/entry,
        same merge-only-what's-passed semantics as the AI pass -- editing
        just the genre doesn't touch the other 5 fields. Any field left as
        the model default (None/"") is simply not included in the update,
        so the client only needs to send what actually changed."""
        path = _safe_music_path(body.filename)
        if path is None or not os.path.isfile(path):
            return {"ok": False, "reason": "file not found"}
        track = next((t for t in music_library.all_tracks() if t["path"] == path), None)
        if track is None:
            return {"ok": False, "reason": "file not found in library"}
        track_key = sanitize_track_key(track["title"], track["artist"])

        fields = {}
        for name in ("explicit", "slow_dance", "never_charted", "decade", "genre", "energy_rank"):
            value = getattr(body, name)
            if value is None:
                continue
            if name == "genre" and value not in config.MUSIC_GENRES:
                return {"ok": False, "reason": f"invalid genre: {value!r}"}
            if name == "energy_rank" and not (config.MUSIC_ENERGY_RANK_MIN <= value <= config.MUSIC_ENERGY_RANK_MAX):
                return {"ok": False, "reason": "energy_rank must be 1-5"}
            fields[name] = value
        if not fields:
            return {"ok": False, "reason": "nothing to update"}

        music_metadata_engine.save_metadata_for(track_key, **fields)
        track_record.touch_edited(path)
        return {"ok": True, "metadata": _serialize_metadata(track_key)}

    class LightPrefsSet(BaseModel):
        filename: str
        dmx_color_index: int | None = None
        dmx_theme_index: int | None = None
        marquee_color_index: int | None = None
        marquee_theme_index: int | None = None
        accent_color_index: int | None = None
        accent_theme_index: int | None = None
        # -1 is a real value for these three (clear the preset/palette or
        # drop the color override), unlike the pairs above where -1 is never sent.
        accent_preset_id: int | None = None
        accent_preset_color_index: int | None = None
        accent_palette_index: int | None = None
        accent_speed: int | None = None  # 0-255, or -1 to clear
        accent_brightness: int | None = None  # 0-255, or -1 to clear

    @app.post("/api/library/light-prefs")
    def library_light_prefs_set(body: LightPrefsSet):
        """Per-song DMX/marquee/outline color+pattern editor (2026-09-17) --
        same "only send what changed" partial-merge convention as
        /api/library/metadata above, but writes through light_prefs_engine
        (a separate storage engine/CSV from music_metadata_engine) via
        save_fixture_look_for(). Editing a song that isn't currently
        playing only touches light_prefs.csv -- it takes effect next time
        that track is confidently identified (drivers/light_prefs_engine.py
        ::apply_prefs_for()), no special-casing needed here."""
        path = _safe_music_path(body.filename)
        if path is None or not os.path.isfile(path):
            return {"ok": False, "reason": "file not found"}
        track = next((t for t in music_library.all_tracks() if t["path"] == path), None)
        if track is None:
            return {"ok": False, "reason": "file not found in library"}
        track_key = sanitize_track_key(track["title"], track["artist"])

        fields = {}
        for name in ("dmx_color_index", "dmx_theme_index",
                     "marquee_color_index", "marquee_theme_index",
                     "accent_color_index", "accent_theme_index"):
            value = getattr(body, name)
            if value is None:
                continue
            if "color_index" in name and not (0 <= value < len(config.DJ_COLOR_PALETTE)):
                return {"ok": False, "reason": f"{name} out of range"}
            fields[name] = value
        if body.accent_preset_id is not None:
            if body.accent_preset_id != light_prefs_engine.NO_LOOK and body.accent_preset_id not in config.ACCENT_PRESETS:
                return {"ok": False, "reason": "accent_preset_id not a known preset"}
            fields["accent_preset_id"] = body.accent_preset_id
        if body.accent_preset_color_index is not None:
            if not (-1 <= body.accent_preset_color_index < len(config.DJ_COLOR_PALETTE)):
                return {"ok": False, "reason": "accent_preset_color_index out of range"}
            fields["accent_preset_color_index"] = body.accent_preset_color_index
        if body.accent_palette_index is not None:
            if not (-1 <= body.accent_palette_index < len(config.ACCENT_PALETTE_NAMES)):
                return {"ok": False, "reason": "accent_palette_index out of range"}
            fields["accent_palette_index"] = body.accent_palette_index
        for name in ("accent_speed", "accent_brightness"):
            value = getattr(body, name)
            if value is None:
                continue
            if not (-1 <= value <= 255):
                return {"ok": False, "reason": f"{name} out of range"}
            fields[name] = value
        if not fields:
            return {"ok": False, "reason": "nothing to update"}

        light_prefs_engine.save_fixture_look(track_key, **fields)
        track_record.touch_edited(path)
        return {"ok": True, "light_prefs": _serialize_light_prefs(track_key)}

    @app.post("/api/library/tag")
    def library_tag_start():
        """Tag Library button: kicks off the decade-backfill + batched
        Haiku pass in the background (drivers/music_metadata_engine.py) --
        returns immediately, client polls /api/library/tag-status for
        progress. Only ever processes tracks that need it (missing or
        incomplete metadata), never re-processes an already-tagged track."""
        started = music_metadata_engine.start_tagging_job()
        if not started:
            return {"ok": False, "reason": "a tagging pass is already running"}
        return {"ok": True}

    @app.get("/api/library/tag-status")
    def library_tag_status():
        return {"ok": True, **music_metadata_engine.tagging_job_status()}

    class YoutubeImportStart(BaseModel):
        url: str

    @app.post("/api/library/youtube-import")
    def library_youtube_import_start(body: YoutubeImportStart):
        """Library page YouTube Import: paste a URL, starts a background
        download+convert job (drivers/youtube_import_engine.py) -- returns
        immediately, client polls /api/library/youtube-import-status for
        progress. Rejects a non-youtube.com/youtu.be URL or a second import
        while one's already running, same guard shape as library_tag_start()."""
        started, reason = youtube_import_engine.start_import(body.url)
        if not started:
            return {"ok": False, "reason": reason}
        return {"ok": True}

    @app.get("/api/library/youtube-import-status")
    def library_youtube_import_status():
        return {"ok": True, **youtube_import_engine.import_status()}

    class LibraryCue(BaseModel):
        filename: str

    @app.post("/api/library/cue")
    def library_cue(body: LibraryCue):
        """Library page Cue button: makes this track the next one a "next"
        move plays (physical/web transport, Auto-DJ's own timer -- any
        trigger of drivers/deck_orchestrator.py::trigger_track_move("next")),
        overriding the normal random pick. One-shot -- cleared the instant
        it's actually used, not sticky across multiple transitions."""
        path = _safe_music_path(body.filename)
        if path is None or not os.path.isfile(path):
            return {"ok": False, "reason": "file not found"}
        deck_orchestrator.set_cued_track(path)
        return {"ok": True}

    @app.post("/api/library/uncue")
    def library_uncue():
        deck_orchestrator.clear_cued_track()
        return {"ok": True}

    def _safe_music_path(filename):
        """Resolves a client-supplied filename to a path INSIDE
        config.MUSIC_DIR, or None if it isn't one. os.path.basename() alone
        already defeats a "../../something" traversal attempt (it discards
        every directory component), but the prefix check is cheap insurance
        against relying on that alone."""
        filename = os.path.basename(str(filename or "").strip())
        if not filename:
            return None
        path = os.path.join(config.MUSIC_DIR, filename)
        music_dir_abs = os.path.abspath(config.MUSIC_DIR) + os.sep
        if not os.path.abspath(path).startswith(music_dir_abs):
            return None
        return path

    @app.post("/api/library/upload")
    async def library_upload(files: list[UploadFile] = File(...)):
        """Library tab upload zone: accepts one or more audio files,
        rejects anything outside music_library.SUPPORTED_EXTENSIONS and
        anything that would collide with a filename already in the library
        (rather than silently overwriting a same-named file that might be a
        completely different song), saves the rest into config.MUSIC_DIR,
        then rescans once at the end -- not per-file, so a multi-file drop
        only costs one tag-reading pass.

        Auto-cues the upload (2026-08-12): a freshly-dropped track becomes
        the next "next" move's pick by default, same as pressing Cue on it
        by hand -- the common case is "I just added this, play it next."
        With multiple files in one drop, the LAST one saved wins the cue
        (arbitrary but unambiguous; there's only ever one cue slot)."""
        os.makedirs(config.MUSIC_DIR, exist_ok=True)
        existing = {os.path.basename(t["path"]) for t in music_library.all_tracks()}
        saved, rejected = [], []
        for f in files:
            name = os.path.basename(f.filename or "")
            ext = os.path.splitext(name)[1].lower()
            if not name or ext not in SUPPORTED_EXTENSIONS:
                rejected.append({"filename": name or "(unnamed)", "reason": "unsupported file type"})
                continue
            if name in existing:
                rejected.append({"filename": name, "reason": "a file with this name already exists"})
                continue
            dest = os.path.join(config.MUSIC_DIR, name)
            try:
                data = await f.read()
                with open(dest, "wb") as out:
                    out.write(data)
                saved.append(name)
                existing.add(name)  # guards against two files in the same upload sharing a name
            except Exception as e:
                rejected.append({"filename": name, "reason": f"write failed: {e}"})

        tracks = music_library.scan() if saved else music_library.all_tracks()
        if saved:
            deck_orchestrator.set_cued_track(os.path.join(config.MUSIC_DIR, saved[-1]))
        return {
            "ok": True, "saved": saved, "rejected": rejected, "track_count": len(tracks),
            "cued_filename": saved[-1] if saved else None,
        }

    class LibraryDelete(BaseModel):
        filename: str

    @app.post("/api/library/delete")
    def library_delete(body: LibraryDelete):
        """Library tab delete button. Irreversible -- the client is expected
        to confirm with the operator before sending this (nothing server-side
        double-checks, same trust level as every other control on this
        unauthenticated local-network remote). Any per-track rows this
        leaves behind in light_prefs.csv/track_cache.json/music_metadata.csv
        are harmless orphans, same as a hand-edited CSV drifting -- no
        cleanup pass needed."""
        path = _safe_music_path(body.filename)
        if path is None:
            return {"ok": False, "reason": "invalid filename"}
        if not os.path.isfile(path):
            return {"ok": False, "reason": "file not found"}
        try:
            os.remove(path)
        except Exception as e:
            return {"ok": False, "reason": f"delete failed: {e}"}
        tracks = music_library.scan()
        return {"ok": True, "track_count": len(tracks)}

    @app.post("/api/announcement/preview")
    def announcement_preview():
        # On-demand sweeper+VO preview -- doesn't touch either deck. Moved
        # here from firing automatically on every manual joystick track
        # move (2026-08-07); this is now the only way to trigger it.
        played = deck_orchestrator.preview_announcement()
        return {"ok": played}

    @app.get("/api/game/categories")
    def game_categories():
        return {"categories": config.WEB_GAME_CATEGORIES}

    @app.post("/api/game/force")
    def game_force(body: GameForce):
        # Lazy import: inputs.gamepad imports web.qr_popup at module scope,
        # so importing gamepad back at THIS module's top level would risk a
        # circular import depending on package init order.
        from inputs.gamepad import force_game_mode
        ok, message = force_game_mode(body.category)
        return {"ok": ok, "message": message}

    @app.post("/api/game/exit")
    def game_exit():
        # Web equivalent of physical Btn7/Btn8 (2026-08-09) -- same abort,
        # not a grade: no score recorded, no win/loss sound.
        from inputs.gamepad import abort_game_mode_early
        abort_game_mode_early()
        return {"ok": True}

    @app.post("/api/game/cancel-question")
    def game_cancel_question():
        # Admin CANCEL QUESTION (2026-10-05): drop whatever quiz is showing
        # (question, grading/scorecard, mystery "Who is this?" teaser,
        # jukebox "TRIVIA QUESTION?" confirm) and go straight to DJ mode.
        from inputs.gamepad import cancel_question
        return {"ok": True, "cancelled": cancel_question()}

    def _question_type_label(q):
        if q.get("category") == "true_false":
            return "True/False"
        if q.get("category") == "identify_band":
            return "Band Name"
        if "product" in q:
            return "Price Game"
        return "Multiple Choice"

    @app.get("/api/host/preview")
    def host_preview():
        # Party Host "Upcoming Question" Preview Panel: full metadata for
        # the next queued question (not merely a peek) so the MC can
        # prepare announcement banter before it ever hits the LED displays.
        if not state.track_question_queue:
            return {"available": False}
        q = state.track_question_queue[0]
        choices = q.get("choices", [])
        correct_index = q.get("correct_index", -1)
        correct_answer = choices[correct_index] if 0 <= correct_index < len(choices) else ""
        return {
            "available": True,
            "type": _question_type_label(q),
            "category": q.get("category", ""),
            "headline": q.get("headline", ""),
            "prompt": q.get("question", ""),
            "full": q.get("full", ""),
            "correct_answer": correct_answer,
            "queue_length": len(state.track_question_queue),
        }

    @app.get("/api/autodj/status")
    def autodj_status():
        remaining = state.auto_dj_track_duration - (time.time() - state.auto_dj_track_started_at)
        return {
            "enabled": state.auto_dj_enabled,
            "remaining_seconds": max(0.0, remaining),
            "duration_seconds": state.auto_dj_track_duration,
            "background": state.show_background,
            "live": state.show_phase == "live",
            "jukebox": state.questions_suppressed,
        }

    @app.get("/api/medley/status")
    def medley_status():
        from drivers import medley_engine
        st = medley_engine.status()
        st["live"] = state.show_phase == "live"
        # Fastest Finger round (2026-11-23): the panel opens with the round's intro, is labelled
        # Fastest Finger, and carries the round's leaderboard (fastest correct taps break ties).
        st["ff_round"] = state.round_type == "fastest_finger" and state.show_phase == "live"
        st["ff_intro"] = bool(state.ff_intro_started_at) and state.ff_intro_kind == "ff"
        st["bed_hold"] = medley_engine.in_bed_hold()     # vocal-drop bed waiting for the host (CONTINUE)
        rows = sorted(state.medley_scores.items(), key=lambda kv: (-kv[1].get("points", 0), kv[1].get("time", 0.0)))
        st["leaderboard"] = [{"name": (state.quiz_players.get(pid) or {}).get("name") or r.get("initials") or "???",
                              "points": r.get("points", 0), "answered": r.get("answered", 0)}
                             for pid, r in rows[:12]]
        if not st["active"]:
            try:
                st["counts"] = medley_engine.pool_counts()
                st["eligible"] = st["counts"]["latest"]
            except Exception:
                st["eligible"] = 0
        return st

    class MedleyOptions(BaseModel):
        source: str | None = None   # latest | green | yellow
        songs: int | None = None
        next_only: bool | None = None

    @app.post("/api/medley/options")
    def medley_options_set(body: MedleyOptions):
        from drivers import medley_engine
        try:
            return {"ok": True, "options": medley_engine.set_options(body.source, body.songs, body.next_only)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}

    @app.post("/api/medley/start")
    def medley_start():
        from drivers import medley_engine
        return medley_engine.start()

    @app.post("/api/medley/continue")
    def medley_continue():
        """CONTINUE on the remote (2026-11-23): the host is done talking over the vocal-drop bed --
        same as a panel button press (announce the winner, then the next song)."""
        from drivers import medley_engine
        return {"ok": medley_engine.end_bed("remote CONTINUE")}

    @app.post("/api/medley/stop")
    def medley_stop():
        from drivers import medley_engine
        return {"ok": medley_engine.stop("web remote")}

    class MedleyEditAdjust(BaseModel):
        field: str          # "start" | "end"
        delta: int = 0      # beats, positive = later

    class MedleyEditResume(BaseModel):
        save: bool = True

    @app.post("/api/medley/edit/begin")
    def medley_edit_begin():
        from drivers import medley_engine
        return medley_engine.edit_begin()

    @app.post("/api/medley/edit/adjust")
    def medley_edit_adjust(body: MedleyEditAdjust):
        from drivers import medley_engine
        return medley_engine.edit_adjust(body.field, body.delta)

    class MedleyEditReplay(BaseModel):
        scope: str = "a_top"   # "a_top" (A -> B) | "b_exit" (B -> next)

    @app.post("/api/medley/edit/replay")
    def medley_edit_replay(body: MedleyEditReplay):
        from drivers import medley_engine
        return medley_engine.edit_replay(body.scope)

    @app.post("/api/medley/replay")
    def medley_replay():
        """REPLAY MEDLEY: the last medley again, in order, with saved edits."""
        from drivers import medley_engine
        return medley_engine.replay()

    @app.post("/api/medley/edit/resume")
    def medley_edit_resume(body: MedleyEditResume):
        from drivers import medley_engine
        return medley_engine.edit_resume(body.save)

    # ------------------------------------------------------------------
    # Medley clip editor + audit (2026-10-01)
    # ------------------------------------------------------------------
    @app.get("/api/library/audio")
    def library_audio(filename: str):
        """The track's audio file for in-browser playback (Range requests
        supported by FileResponse, so seeking works before the download ends)."""
        path = _safe_music_path(filename)
        if path is None or not os.path.isfile(path):
            return JSONResponse({"ok": False, "reason": "file not found"}, status_code=404)
        return FileResponse(path)

    def _clip_context(filename):
        from drivers import medley_engine
        path = _safe_music_path(filename)
        if path is None or not os.path.isfile(path):
            return None
        name = os.path.basename(path)
        track = next((t for t in music_library.all_tracks() if t["path"] == path), None)
        a = medley_engine._load(medley_engine._analysis, config.MEDLEY_ANALYSIS_FILE).get(name)
        return name, track, a

    @app.get("/api/medley/clip")
    def medley_clip_get(filename: str):
        from drivers import medley_engine
        ctx = _clip_context(filename)
        if ctx is None:
            return {"ok": False, "reason": "file not found"}
        name, track, a = ctx
        has_grid = bool(a and "bpm" in a)
        grid_ok = has_grid and a.get("grid_conf", 0) >= config.MEDLEY_MIN_GRID_CONF
        hook = None
        if a and a.get("hooks"):
            h = a["hooks"][0]
            hook = {"start": h["start"], "end": h["start"] + h["bars"] * 240.0 / h.get("bpm", a["bpm"])}
        return {
            "ok": True, "filename": name,
            "title": track["title"] if track else name, "artist": track["artist"] if track else "",
            "duration": track["duration"] if track else (a or {}).get("duration"),
            "bpm": a.get("bpm") if has_grid else None,
            "beat_phase": a.get("beat_phase") if has_grid else None,
            "grid_conf": a.get("grid_conf") if has_grid else None,
            "grid_ok": grid_ok, "hook": hook,
            "clip": track_record.get_clip(name),
            "pool": medley_engine.pool_report().get(name),
            "live": state.show_phase == "live",
        }

    class MedleyClipSave(BaseModel):
        filename: str
        start: float
        end: float

    @app.post("/api/medley/clip")
    def medley_clip_save(body: MedleyClipSave):
        ctx = _clip_context(body.filename)
        if ctx is None:
            return {"ok": False, "reason": "file not found"}
        name, track, a = ctx
        dur = (track or {}).get("duration") or (a or {}).get("duration") or 0
        if not (0 <= body.start < body.end <= dur + 0.5):
            return {"ok": False, "reason": "in/out must satisfy 0 <= in < out <= track length"}
        if body.end - body.start < 2.0:
            return {"ok": False, "reason": "clip must be at least 2 seconds"}
        if body.end - body.start > 90.0:
            return {"ok": False, "reason": "clip can be at most 90 seconds"}
        clip = track_record.save_clip(name, body.start, body.end, (a or {}).get("bpm"))
        return {"ok": True, "clip": clip}

    class FilenameBody(BaseModel):
        filename: str

    @app.post("/api/medley/clip/delete")
    def medley_clip_delete(body: FilenameBody):
        return {"ok": track_record.delete_clip(os.path.basename(body.filename))}

    class MedleyPoolSet(BaseModel):
        filename: str
        mode: str  # "include" | "exclude" | "auto"

    @app.post("/api/medley/pool")
    def medley_pool_set(body: MedleyPoolSet):
        from drivers import medley_engine
        if body.mode not in ("include", "exclude", "auto"):
            return {"ok": False, "reason": "mode must be include, exclude or auto"}
        path = _safe_music_path(body.filename)
        if path is None or not os.path.isfile(path):
            return {"ok": False, "reason": "file not found"}
        name = os.path.basename(path)
        medley_engine.set_pool_override(name, body.mode)
        track_record.touch_edited(name)
        return {"ok": True, "pool": medley_engine.pool_report().get(name)}

    # ---- question audit (drivers/question_audit.py). Plain `def` handlers
    # run in FastAPI's threadpool, so the ones that wait on the AI
    # (generate/audit one) don't stall the server.
    @app.get("/api/questions/overview")
    def questions_overview():
        from drivers import question_sync
        return {"ok": True, **question_audit.overview(), "job": question_audit.job_status(),
                "sync": question_sync.status()}

    @app.get("/api/questions/song")
    def questions_song(key: str):
        return {"ok": True, **question_audit.song_detail(key)}

    @app.get("/api/questions/job")
    def questions_job():
        return {"ok": True, "job": question_audit.job_status()}

    class QuestionJobStart(BaseModel):
        scope: str = "unaudited"   # audit: "unaudited" | "amber"
        percent: float = 100       # share of the waiting songs, picked at random

    @app.get("/api/questions/audit/estimate")
    def questions_audit_estimate(scope: str = "unaudited"):
        return question_audit.audit_estimate(scope)

    @app.post("/api/questions/generate/start")
    def questions_generate_start(wording_only: bool = False):
        return question_audit.start_generate(wording_only=wording_only)

    @app.post("/api/questions/audit/start")
    def questions_audit_start(body: QuestionJobStart):
        return question_audit.start_audit(body.scope, body.percent)

    @app.post("/api/questions/job/stop")
    def questions_job_stop():
        return {"ok": question_audit.stop_job()}

    # Offline audit done in Claude Code (subscription, no API credits).
    @app.get("/api/questions/offline/export")
    def questions_offline_export(songs: int = 35, seed: int | None = None):
        return question_audit.export_batch(max(1, min(songs, 300)), seed)

    class OfflineImport(BaseModel):
        results: list[dict]

    @app.post("/api/questions/offline/import")
    def questions_offline_import(body: OfflineImport):
        return question_audit.import_results(body.results)

    class QuestionSave(BaseModel):
        key: str
        qid: str | None = None
        type: str = "mc"
        question: str = ""
        question_long: str = ""
        choices: list[str] = []
        choices_long: list[str] = []
        correct_index: int = -1
        correction: str = ""
        headline: str = ""
        full: str = ""
        verify: bool = False

    @app.post("/api/questions/save")
    def questions_save(body: QuestionSave):
        d = body.model_dump()
        return question_audit.save_question(d.pop("key"), d)

    class QuestionRef(BaseModel):
        key: str
        qid: str
        flag: bool = True    # verify: True = verified, False = clear it
        deep: bool = False   # audit-one: use the bigger model

    @app.post("/api/questions/verify")
    def questions_verify(body: QuestionRef):
        return question_audit.set_verified(body.key, body.qid, body.flag)

    @app.post("/api/questions/delete")
    def questions_delete(body: QuestionRef):
        return question_audit.delete_question(body.key, body.qid)

    @app.post("/api/questions/audit-one")
    def questions_audit_one(body: QuestionRef):
        try:
            return {"ok": True, "question": question_audit.audit_question(body.key, body.qid, deep=body.deep)}
        except question_audit.AIError as e:
            return {"ok": False, "reason": f"AI audit failed: {e}"}
        except ValueError as e:
            return {"ok": False, "reason": str(e)}

    class QuestionAiAdd(BaseModel):
        key: str

    @app.post("/api/questions/ai-add")
    def questions_ai_add(body: QuestionAiAdd):
        return question_audit.ai_add_question(body.key)

    class QuestionWording(BaseModel):
        key: str
        question: str = ""
        choices: list[str] = []
        tf: bool = False

    @app.post("/api/questions/make-short")
    def questions_make_short(body: QuestionWording):
        # Long (phone) wording in -> LED wording out. Not saved.
        try:
            return {"ok": True, **question_audit.generate_short(
                question_audit.song_ref(body.key), body.question, body.choices, body.tf)}
        except question_audit.AIError as e:
            return {"ok": False, "reason": str(e)}

    @app.post("/api/questions/make-long")
    def questions_make_long(body: QuestionWording):
        try:
            return {"ok": True, **question_audit.generate_long(
                question_audit.song_ref(body.key), body.question, body.choices)}
        except question_audit.AIError as e:
            return {"ok": False, "reason": str(e)}

    # ---- library audit: compare the library against every per-track store
    _audit_job = {"running": False, "what": "", "done": 0, "total": 0, "error": None}

    @app.get("/api/library/audit")
    def library_audit():
        res = track_record.audit(
            music_library.all_tracks(), music_metadata_engine.get_metadata_for,
            light_prefs_engine.get_prefs_for, sanitize_track_key)
        return {"ok": True, **res, "job": dict(_audit_job)}

    @app.get("/api/library/audit/status")
    def library_audit_status():
        return {"ok": True, **_audit_job}

    class AuditFix(BaseModel):
        what: str  # "tags" | "medley_analysis" | "cues"

    @app.post("/api/library/audit/fix")
    def library_audit_fix(body: AuditFix):
        if body.what == "tags":
            if not music_metadata_engine.start_tagging_job():
                return {"ok": False, "reason": "a tagging pass is already running"}
            return {"ok": True, "started": "tags"}
        if body.what not in ("medley_analysis", "cues"):
            return {"ok": False, "reason": "unknown fix"}
        if _audit_job["running"]:
            return {"ok": False, "reason": f"{_audit_job['what']} is already running"}
        res = track_record.audit(
            music_library.all_tracks(), music_metadata_engine.get_metadata_for,
            light_prefs_engine.get_prefs_for, sanitize_track_key)
        todo = list(res["categories"][body.what]["files"])
        _audit_job.update(running=True, what=body.what, done=0, total=len(todo), error=None)

        def worker():
            try:
                if body.what == "medley_analysis":
                    from drivers import medley_analysis as eng
                    cache_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                              config.MEDLEY_ANALYSIS_FILE)
                else:
                    from drivers import track_cue_engine as eng
                    cache_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                              config.TRACK_CUES_FILE)
                cache = eng.load_cache(cache_path)
                for i, name in enumerate(todo, 1):
                    path = _safe_music_path(name)
                    try:
                        r = eng.analyze(path)
                    except Exception as e:
                        r = {"error": str(e)[:200]}
                    r["sig"] = eng._sig(path)
                    cache[name] = r
                    _audit_job["done"] = i
                    if i % 10 == 0:
                        eng.save_cache(cache_path, cache)
                eng.save_cache(cache_path, cache)
            except Exception as e:
                _audit_job["error"] = str(e)[:200]
            finally:
                _audit_job["running"] = False

        threading.Thread(target=worker, name=f"audit-{body.what}", daemon=True).start()
        return {"ok": True, "started": body.what, "total": len(todo)}

    # ---- outline (accent) WLED board audit
    def _accent_fetch(host):
        import json as _json
        import urllib.request

        def get(path):
            with urllib.request.urlopen(f"http://{host}{path}", timeout=6) as r:
                return _json.loads(r.read().decode("utf-8", "replace"))

        info = get("/json/info")
        if str(info.get("mac", "")).lower() != config.ACCENT_WLED_MAC.lower():
            raise ValueError(f"that board's MAC is {info.get('mac')}, not the outline board ({config.ACCENT_WLED_MAC})")
        presets = get("/presets.json")
        eff, pal, fxdata = get("/json/eff"), get("/json/pal"), get("/json/fxdata")
        try:
            cfg = get("/json/cfg")
            ar = (cfg.get("um") or {}).get("AudioReactive") or {}
        except Exception:
            ar = {}
        out = []
        for k in sorted((k for k in presets if k != "0"), key=int):
            p = presets[k]
            seg = next((x for x in (p.get("seg") or []) if x and x.get("stop", 0) > 0), {})
            fx = seg.get("fx")
            flags = ""
            if isinstance(fx, int) and fx < len(fxdata):
                parts = str(fxdata[fx]).split(";")
                flags = parts[3] if len(parts) > 3 else ""
            out.append({
                "id": int(k), "name": p.get("n", ""), "fx": fx,
                "fx_name": eff[fx] if isinstance(fx, int) and fx < len(eff) else None,
                "pal_name": pal[seg["pal"]] if isinstance(seg.get("pal"), int) and seg["pal"] < len(pal) else None,
                "audioreactive": ("v" in flags) or ("f" in flags),
                "segments": sum(1 for x in (p.get("seg") or []) if x and x.get("stop", 0) > 0),
                "bri": p.get("bri"),
            })
        return {"info": info, "presets": out, "audioreactive_usermod": ar}

    @app.get("/api/accent/audit")
    def accent_audit(host: str = ""):
        host = host.strip()
        if not host:
            return {"ok": False, "error": "enter the outline board's IP address (WLED app > Info > IP)"}
        try:
            data = _accent_fetch(host)
        except Exception as e:
            return {"ok": False, "error": f"couldn't audit {host}: {e}"}
        known = config.ACCENT_PRESETS
        rows = []
        for p in data["presets"]:
            if p["id"] not in known:
                p["status"] = "new"
            elif known[p["id"]] != p["name"]:
                p["status"] = f"renamed (was '{known[p['id']]}')"
            else:
                p["status"] = "in sync"
            p["marked_audioreactive"] = p["id"] in config.ACCENT_AUDIOREACTIVE_PRESETS
            rows.append(p)
        live_ids = {p["id"] for p in data["presets"]}
        missing = [{"id": i, "name": n} for i, n in sorted(known.items()) if i not in live_ids]
        leds = (data["info"].get("leds") or {}).get("count")
        ar = data["audioreactive_usermod"]
        return {
            "ok": True, "host": host, "presets": rows, "missing_on_board": missing,
            "leds": leds, "leds_expected": config.ACCENT_TOTAL_LEDS,
            "audioreactive": {"enabled": ar.get("enabled"), "analog_pin": (ar.get("analogmic") or {}).get("pin")},
            "in_sync": all(r["status"] == "in sync" and r["marked_audioreactive"] == r["audioreactive"] for r in rows)
                       and not missing,
        }

    _ACCENT_SNAPSHOT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "accent_presets.json")

    def _accent_saved_host():
        import json as _json
        try:
            with open(_ACCENT_SNAPSHOT_PATH, "r", encoding="utf-8") as f:
                return str(_json.load(f).get("host") or "")
        except Exception:
            return ""

    def _accent_is_board(host, timeout):
        """True if `host` answers WLED's /json/info with the outline board's MAC."""
        import json as _json
        import urllib.request
        try:
            with urllib.request.urlopen(f"http://{host}/json/info", timeout=timeout) as r:
                return str(_json.loads(r.read().decode("utf-8", "replace")).get("mac", "")).lower() == config.ACCENT_WLED_MAC.lower()
        except Exception:
            return False

    def _accent_find_host(hint=""):
        """Finds the outline board on the LAN without being told its IP: the
        hint / last-known host first, then its mDNS name, then a parallel scan
        of this machine's /24 for a WLED with the right MAC (the board's DHCP
        address moves around). Returns the host or None."""
        from concurrent.futures import ThreadPoolExecutor
        mac6 = config.ACCENT_WLED_MAC[-6:].lower()
        quick = [h for h in (hint.strip(), _accent_saved_host(), f"wled-{mac6}.local") if h]
        for h in dict.fromkeys(quick):
            if _accent_is_board(h, 2.5):
                return h
        prefix = get_lan_ip().rsplit(".", 1)[0]
        ips = [f"{prefix}.{i}" for i in range(1, 255)]
        with ThreadPoolExecutor(max_workers=64) as ex:
            for ip, ok in zip(ips, ex.map(lambda ip: _accent_is_board(ip, 1.2), ips)):
                if ok:
                    return ip
        return None

    def _accent_write_snapshot(data, host):
        """Writes accent_presets.json and refreshes config's dicts in place.
        Returns what changed vs. the previous list."""
        import json as _json
        before = dict(config.ACCENT_PRESETS)
        snap = {"presets": {str(p["id"]): p["name"] for p in data["presets"]},
                "audioreactive": [p["id"] for p in data["presets"] if p["audioreactive"]],
                "host": host, "synced_at": time.time()}
        with open(_ACCENT_SNAPSHOT_PATH + ".tmp", "w", encoding="utf-8") as f:
            _json.dump(snap, f, indent=1, sort_keys=True)
        os.replace(_ACCENT_SNAPSHOT_PATH + ".tmp", _ACCENT_SNAPSHOT_PATH)
        config._load_accent_presets_snapshot()
        after = config.ACCENT_PRESETS
        return {"presets": len(after), "audioreactive": sorted(config.ACCENT_AUDIOREACTIVE_PRESETS),
                "added": [{"id": i, "name": n} for i, n in sorted(after.items()) if i not in before],
                "renamed": [{"id": i, "was": before[i], "now": n} for i, n in sorted(after.items()) if i in before and before[i] != n],
                "removed": [{"id": i, "name": n} for i, n in sorted(before.items()) if i not in after]}

    class AccentImport(BaseModel):
        host: str = ""

    @app.post("/api/accent/presets/import")
    def accent_presets_import(body: AccentImport):
        """One-tap "Import latest WLED presets": finds the outline board (no IP
        needed), reads its /presets.json, and adopts the list -- dropdowns, the
        per-song picker and the sound-reactive flags all follow."""
        host = _accent_find_host(body.host)
        if not host:
            return {"ok": False, "error": "Couldn't find the outline board on the network. Its WiFi may be off - "
                                          "type its IP (WLED app > Info) into the box under 'Audit outline board presets' and try again."}
        data, err = None, None
        for _attempt in range(4):       # the board's web server stalls now and then; just ask again
            try:
                data = _accent_fetch(host)
                break
            except Exception as e:
                err = e
                time.sleep(1.0)
        if data is None:
            return {"ok": False, "error": f"Found the board at {host} but couldn't read its presets ({err}). Try again in a moment."}
        return {"ok": True, "host": host, **_accent_write_snapshot(data, host)}

    class AccentSync(BaseModel):
        host: str

    @app.post("/api/accent/audit/sync")
    def accent_audit_sync(body: AccentSync):
        """Writes accent_presets.json from the board's own presets and updates
        config.ACCENT_PRESETS / ACCENT_AUDIOREACTIVE_PRESETS in place (the
        engine and dropdowns read those dicts), replacing the old hand-copy."""
        try:
            data = _accent_fetch(body.host.strip())
        except Exception as e:
            return {"ok": False, "error": f"couldn't read {body.host}: {e}"}
        return {"ok": True, **_accent_write_snapshot(data, body.host.strip())}

    @app.post("/api/medley/sweepers")
    def medley_sweepers():
        """Cycle the medley sweeper class: off -> medley -> all -> off."""
        order = ["off", "medley", "all"]
        state.medley_sweeper_mode = order[(order.index(state.medley_sweeper_mode) + 1) % 3]
        return {"ok": True, "mode": state.medley_sweeper_mode}

    @app.post("/api/jukebox/toggle")
    def jukebox_toggle():
        """Live show: flips between jukebox (no questions) and trivia-enabled
        -- works for the auto-start show and hosted shows alike."""
        if state.show_phase != "live":
            return {"ok": False, "error": "the show isn't live"}
        state.questions_suppressed = not state.questions_suppressed
        state.trivia_confirm_active = False
        print(f"[JUKEBOX] Web remote -> {'jukebox (no questions)' if state.questions_suppressed else 'trivia ON'}")
        return {"ok": True, "jukebox": state.questions_suppressed}

    @app.post("/api/autodj/skip10")
    def autodj_skip10():
        # Pulls the elapsed-track window forward -- auto_dj_engine.update()
        # already reads started_at/duration every frame, no new engine hook
        # needed (see drivers/auto_dj_engine.py).
        state.auto_dj_track_started_at -= config.WEB_AUTODJ_SKIP_SECONDS
        return {"ok": True}

    @app.post("/api/autodj/add10")
    def autodj_add10():
        # Mirror image of skip10: pushes the elapsed-track window back, i.e.
        # buys the host more time before the auto-advance transition arms.
        # Clamped so "elapsed" can never go negative (a track that just
        # started can't be pushed to "not started yet").
        state.auto_dj_track_started_at = min(
            time.time(),
            state.auto_dj_track_started_at + config.WEB_AUTODJ_ADD_SECONDS,
        )
        return {"ok": True}

    @app.post("/api/autodj/audition")
    def autodj_audition():
        """Jump the playing track to AUDITION_LEAD_SECONDS before its
        transition point -- see auto_dj_engine.audition_ending() (the
        physical yellow button shares it)."""
        return auto_dj_engine.audition_ending()

    @app.post("/api/hook-words/demo")
    def hook_words_demo():
        """HOOK WORDS DEMO: plays the saved song a few seconds before its
        hook phrase (drivers/hook_words.py)."""
        from drivers import hook_words
        return hook_words.demo()

    @app.post("/api/autodj/skip-now")
    def autodj_skip_now():
        deck_orchestrator.trigger_track_move("next")
        auto_dj_engine.notify_manual_track_move()
        return {"ok": True}

    @app.post("/api/autodj/toggle")
    def autodj_toggle():
        # Virtual Gamepad "Toggle Auto-DJ" -- the only way to toggle it now
        # (2026-08-12: removed from physical Btn4, too easy to bump by
        # accident -- see inputs/gamepad.py's JOYBUTTONDOWN dispatch).
        auto_dj_engine.toggle_auto_dj()
        return {"ok": True, "enabled": state.auto_dj_enabled}

    @app.post("/api/autoadvance/toggle")
    def autoadvance_toggle():
        # Remote checkbox: skip to the next song once all questions are in and
        # the leaderboard has been shown (auto_dj_engine._quiz_done_advance_due).
        state.auto_advance_after_quiz = not state.auto_advance_after_quiz
        print(f"[AUTO-DJ] Auto-advance after quiz -> {state.auto_advance_after_quiz}")
        return {"ok": True, "enabled": state.auto_advance_after_quiz}

    @app.get("/api/failover/status")
    def failover_status():
        # Backup-Pi failover panel (drivers/failover_engine.py): who has the
        # show and, on the other Pi, where it is.
        from drivers import failover_engine
        return failover_engine.status()

    @app.post("/api/failover/take")
    def failover_take():
        # TAKE CONTROL: this Pi claims the show and resumes on the next song.
        from drivers import failover_engine
        return failover_engine.request_take()

    @app.post("/api/failover/resume-last")
    def failover_resume_last(which: str = "last"):
        # Setup page RESUME LAST SHOW / RESUME PREVIOUS SHOW (?which=prev, 2026-12-15): this machine
        # picks one of its two saved shows back up where it was.
        from drivers import failover_engine
        return failover_engine.request_resume_last("prev" if which == "prev" else "last")

    class TvViewSet(BaseModel):
        enabled: bool

    @app.get("/api/tv-view")
    def tv_view_get():
        # Setup page "TV view" box (2026-12-07): the full board on a screen plugged into the Pi's HDMI.
        from graphics import tv_view, rig_feed
        try:
            screen = rig_feed.screen_status()
        except Exception as e:
            screen = {"error": str(e)}
        return {"ok": True, "enabled": tv_view.enabled(), "practice": bool(config.PRACTICE_RIG),
                "screen": screen}

    @app.post("/api/tv-view/restart")
    def tv_view_restart():
        # 2026-12-12: RESTART TV PICTURE -- the same as unplugging and replugging the HDMI cable.
        from graphics import rig_feed
        rig_feed.restart_viewer()
        return {"ok": True}

    @app.post("/api/tv-view")
    def tv_view_set(body: TvViewSet):
        from graphics import tv_view
        if config.PRACTICE_RIG:
            return {"ok": True, "enabled": True, "practice": True}
        return {"ok": True, "enabled": tv_view.set_enabled(body.enabled), "practice": False}

    @app.post("/api/autoadvance/linger")
    def autoadvance_linger(body: LingerSet):
        # Remote slider: how long to stay on a song after its quiz is done
        # (0 = advance right away, 100 = at the song's normal end).
        return {"ok": True, "pct": auto_dj_engine.set_linger(body.pct)}

    @app.post("/api/announcement/toggle")
    def announcement_toggle():
        # Virtual Gamepad "Announcements" checkbox -- same engine hook as
        # physical Btn1 tap (drivers/auto_dj_engine.py::toggle_auto_announce()).
        # Governs BOTH Auto-DJ's automatic transitions and manual "next"/
        # "back" (deck_orchestrator.trigger_track_move checks this same flag).
        auto_dj_engine.toggle_auto_announce()
        return {"ok": True, "enabled": state.auto_announce_setting}

    @app.post("/api/transport/next")
    def transport_next():
        # Mirrors the physical gamepad's X- axis (DJ mode "Next Track").
        from drivers import round_engine
        if round_engine.ff_intro_active():
            round_engine.ff_intro_skip("NEXT TRACK (admin)")   # Fastest Finger intro: start the medley
            return {"ok": True}
        deck_orchestrator.trigger_track_move("next")
        auto_dj_engine.notify_manual_track_move()
        return {"ok": True}

    @app.post("/api/transport/prev")
    def transport_prev():
        # Mirrors the physical gamepad's X+ axis (DJ mode "Previous Track").
        deck_orchestrator.trigger_track_move("back")
        auto_dj_engine.notify_manual_track_move()
        return {"ok": True}

    @app.post("/api/mixer/volume")
    def mixer_volume(body: VolumeDelta):
        handle_dj_volume(body.delta)
        return {"ok": True, "music_volume": state.music_volume}

    class VolumeSet(BaseModel):
        volume: int

    @app.post("/api/mixer/set-volume")
    def mixer_set_volume(body: VolumeSet):
        # Volume slider (2026-08-12): sends the live position as the
        # operator drags rather than a relative nudge -- set_dj_volume()
        # shares handle_dj_volume()'s Price Game duck-awareness rather than
        # duplicating it.
        set_dj_volume(body.volume)
        return {"ok": True, "music_volume": state.music_volume}

    # Per-fixture-type DJ look control (2026-09-17) -- replaces the old
    # single /api/dmx/scene, which drove DMX/marquee/outline identically
    # off one shared color_index/theme_index pair. "feature" is one of
    # config.DJ_FEATURE_ORDER ("dmx"/"marquee"/"outline"), matching the new
    # joypad Btn9 (inputs/gamepad.py::handle_feature_select). One
    # parameterized route rather than three near-identical ones, mirroring
    # this codebase's general preference for shared dispatch tables
    # (ACTION_HANDLERS, ACTIONS) over copy-pasted per-surface code.
    _DJ_FEATURE_STATE_PREFIX = {"dmx": "dmx", "marquee": "marquee", "outline": "accent"}
    _DJ_FEATURE_THEME_COUNT = {
        "dmx": lambda: config.DJ_THEME_COUNT,
        "marquee": lambda: len(config.MARQUEE_THEME_NAMES),
        "outline": lambda: len(config.ACCENT_EFFECT_NAMES),
    }

    @app.post("/api/dj-look/propagate-colors")
    def dj_look_propagate_colors():
        """"Propagate Colors" (2026-09-27 request): the outline strip is the
        color "master" for a song's look (see the markup comment above the
        Advanced panel's "Outline Strip (Accent)" section) -- this takes
        whatever primary swatch it's currently showing (state.
        accent_color_index) and applies that same swatch as DMX's and
        marquee's own primary color too, a one-click way to bring all three
        surfaces onto the same color without dialing each one in by hand.
        Pattern/theme and gradient mode are untouched on either -- only the
        color.

        Registered ahead of the /api/dj-look/{feature} wildcard route below
        -- Starlette matches path routes in registration order, not by
        specificity, so a literal route placed AFTER a same-prefix
        {parameter} route never gets a chance to match (confirmed live
        2026-09-27: this and the copy/paste routes below were silently
        swallowed by dj_look_set()'s `feature` wildcard until moved here)."""
        state.dmx_color_index = state.accent_color_index
        state.marquee_color_index = state.accent_color_index
        light_prefs_engine.mark_dirty()
        return {"ok": True, "dmx_color_index": state.dmx_color_index,
                "marquee_color_index": state.marquee_color_index}

    # Fields that make up "the entire lighting settings" for dj_look_copy/
    # dj_look_paste below -- deliberately the same set light_prefs_engine.
    # save_prefs_for()/apply_prefs_for() persist per-song (minus tempo_period,
    # which is a BPM setting, not a "lighting" one). A plain module-level
    # dict rather than anything persisted to disk -- this is a same-session
    # operator scratch clipboard ("copy this song's look, skip to the next
    # track, paste it there too"), not a saved show asset.
    _LIGHTING_CLIPBOARD_FIELDS = (
        "dmx_color_index", "dmx_theme_index", "dmx_gradient_mode",
        "marquee_color_index", "marquee_theme_index", "marquee_gradient_mode",
        "accent_color_index", "accent_theme_index", "accent_gradient_mode",
        "accent_palette_index", "accent_preset_id", "accent_preset_color_index",
        "accent_speed", "accent_brightness", "accent_fx_rgb", "accent_bg_rgb",
    )
    _lighting_clipboard = {"snapshot": None}  # single key mutated in place -- no rebinding, so no nonlocal/global needed

    @app.post("/api/dj-look/copy")
    def dj_look_copy():
        """"Copy Lighting Settings" -- snapshots the currently-live DMX/
        marquee/outline color+pattern+gradient (+ outline palette/preset)
        into this same-session clipboard, for dj_look_paste() below to apply
        to whatever song is playing when the operator hits "Paste". Also
        registered ahead of the {feature} wildcard route -- see
        dj_look_propagate_colors()'s docstring above."""
        _lighting_clipboard["snapshot"] = {field: getattr(state, field) for field in _LIGHTING_CLIPBOARD_FIELDS}
        return {"ok": True, "copied": True}

    @app.post("/api/dj-look/paste")
    def dj_look_paste():
        """"Paste Lighting Settings" -- applies the last dj_look_copy()
        snapshot to the current live state (i.e. whatever song is playing
        right now), then marks it dirty so light_prefs_engine's normal
        debounced save (drivers/light_prefs_engine.py::update()) persists it
        to THIS song's own light_prefs.csv row, same as any other manual
        color/pattern adjustment."""
        snapshot = _lighting_clipboard["snapshot"]
        if snapshot is None:
            return {"ok": False, "error": "Nothing copied yet"}
        for field, value in snapshot.items():
            setattr(state, field, value)
        light_prefs_engine.mark_dirty()
        return {"ok": True, "pasted": True}

    @app.post("/api/dj-look/{feature}")
    def dj_look_set(feature: str, body: DjLookSet):
        if feature not in _DJ_FEATURE_STATE_PREFIX:
            return {"ok": False, "error": f"unknown feature {feature!r}"}
        prefix = _DJ_FEATURE_STATE_PREFIX[feature]
        if body.color_index is not None:
            setattr(state, f"{prefix}_color_index",
                    max(0, min(len(config.DJ_COLOR_PALETTE) - 1, body.color_index)))
        if body.theme_index is not None:
            theme_count = _DJ_FEATURE_THEME_COUNT[feature]()
            setattr(state, f"{prefix}_theme_index", max(0, min(theme_count - 1, body.theme_index)))
        if body.gradient_mode is not None and body.gradient_mode in config.GRADIENT_MODES:
            setattr(state, f"{prefix}_gradient_mode", body.gradient_mode)
        if body.palette_index is not None and feature == "outline":
            # -1 = none (fall back to accent_color_index's flat swatch) -- same sentinel convention as accent_preset_id.
            state.accent_palette_index = max(-1, min(len(config.ACCENT_PALETTE_NAMES) - 1, body.palette_index))
        light_prefs_engine.mark_dirty()
        result = {
            "ok": True,
            "color_index": getattr(state, f"{prefix}_color_index"),
            "theme_index": getattr(state, f"{prefix}_theme_index"),
            "gradient_mode": getattr(state, f"{prefix}_gradient_mode"),
        }
        if feature == "outline":
            result["palette_index"] = state.accent_palette_index
        return result

    def _hex(v):
        return None if v is None else "#%02x%02x%02x" % tuple(v)

    def _accent_colors_status():
        """What the outline's two WLED color slots are: the operator's custom
        pick (None = auto) and what the show is actually sending right now."""
        sent = state.accent_colors_sent
        return {"fx_custom": None if state.accent_fx_rgb < 0 else "#%06x" % state.accent_fx_rgb,
                "bg_custom": None if state.accent_bg_rgb < 0 else "#%06x" % state.accent_bg_rgb,
                "fx_sent": _hex(sent[0]) if sent else None, "bg_sent": _hex(sent[1]) if sent else None}

    @app.post("/api/accent/color/set")
    def accent_color_set(body: AccentColorSet):
        if body.slot not in ("fx", "bg"):
            return {"ok": False, "error": "slot must be fx or bg"}
        val = -1
        if body.rgb:
            try:
                val = int(body.rgb.lstrip("#"), 16) & 0xFFFFFF
            except ValueError:
                return {"ok": False, "error": "rgb must be #rrggbb"}
        setattr(state, f"accent_{body.slot}_rgb", val)
        light_prefs_engine.mark_dirty()
        return {"ok": True, "accent_colors": _accent_colors_status()}

    @app.get("/api/accent/transition")
    def accent_transition_get():
        return {"ok": True, **accent_engine.transition_options(),
                "styles": [[k, label] for k, label, _ in accent_engine.TRANSITION_STYLES]}

    @app.post("/api/accent/transition")
    def accent_transition_set(body: AccentTransitionSet):
        try:
            return {"ok": True, **accent_engine.set_transition_options(body.song, body.medley)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}

    @app.post("/api/accent/transition/preview")
    def accent_transition_preview(body: AccentTransitionPreview):
        if not accent_engine.available():
            return {"ok": False, "error": "outline board not connected"}
        try:
            accent_engine.preview_transition(body.style)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True}

    @app.get("/api/dj-look/status")
    def dj_look_status():
        # Sync source for the admin panel's swatch pickers/dropdowns/
        # checkboxes/speed slider on page load and poll -- no equivalent
        # readback existed for the old shared dj_color_index/dj_theme_index.
        return {
            "ok": True,
            "selected_feature": state.dj_selected_feature,
            "dmx": {"color_index": state.dmx_color_index, "theme_index": state.dmx_theme_index,
                    "gradient_mode": state.dmx_gradient_mode, "speed_div": state.dmx_speed_div},
            "panel_leds_fx": state.panel_leds_fx,
            "marquee": {"color_index": state.marquee_color_index, "theme_index": state.marquee_theme_index,
                        "gradient_mode": state.marquee_gradient_mode},
            "outline": {"color_index": state.accent_color_index, "theme_index": state.accent_theme_index,
                        "gradient_mode": state.accent_gradient_mode, "palette_index": state.accent_palette_index},
            "blank_lower_marquees": state.blank_lower_marquees,
            "marquee_dials": _marquee_dials_status(),
            "accent_colors": _accent_colors_status(),
            "accent_speed": state.accent_speed,
            "accent_brightness": state.accent_brightness,
            "accent_sound_enabled": state.accent_sound_enabled,
            "accent_orchestrator_enabled": state.accent_orchestrator_enabled,
            "accent_preset_id": state.accent_preset_id,
            "accent_preset_color_index": state.accent_preset_color_index,
        }

    _FAV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             config.ACCENT_FX_FAVORITES_FILE)

    def _outline_favorites():
        try:
            with open(_FAV_PATH, encoding="utf-8") as f:
                return sorted({int(x) for x in json.load(f)})
        except (OSError, ValueError, TypeError):
            return []

    @app.post("/api/accent/fx-favorite")
    def accent_fx_favorite(body: AccentFxFavorite):
        favs = set(_outline_favorites())
        (favs.add if body.on else favs.discard)(body.fx)
        with open(_FAV_PATH + ".tmp", "w", encoding="utf-8") as f:
            json.dump(sorted(favs), f)
        os.replace(_FAV_PATH + ".tmp", _FAV_PATH)
        return {"ok": True, "favorites": sorted(favs)}

    @app.get("/api/dj-look/options")
    def dj_look_options():
        # Single source the admin panel's swatch pickers/dropdowns populate
        # from at load time, rather than hardcoding config.py's lists into
        # index.html (the same "keep in sync by hand" gap the old theme-
        # slider/color-slider comments used to warn about).
        return {
            "ok": True,
            "colors": [{"index": i, "name": c.name, "r": c[0], "g": c[1], "b": c[2]}
                       for i, c in enumerate(config.DJ_COLOR_PALETTE)],
            "dmx_theme_names": config.DJ_THEME_NAMES,
            "marquee_theme_names": config.MARQUEE_THEME_NAMES,
            "outline_theme_names": config.ACCENT_EFFECT_NAMES,
            # Per effect (same index): [dims, sound] from WLED 16.0.1's own
            # effect metadata, or null for an empty RSVD slot -- drives the
            # remote's Strip / Sound / Favorites filters.
            "outline_theme_meta": [list(wled_fx_meta.FX_META[i]) if i in wled_fx_meta.FX_META else None
                                   for i in range(len(config.ACCENT_EFFECT_NAMES))],
            "outline_favorites": _outline_favorites(),
            # PLACEHOLDER list, not yet verified against this board's own
            # /json/pal -- see config.ACCENT_PALETTE_NAMES' header comment.
            "outline_palette_names": config.ACCENT_PALETTE_NAMES,
            "gradient_modes": list(config.GRADIENT_MODES),
            "feature_order": list(config.DJ_FEATURE_ORDER),
            # The outline board's own saved WLED presets (static config
            # snapshot, no live board fetch) and which of them accept a
            # color override -- the UI only offers a color picker for those.
            "outline_presets": [{"id": pid, "name": name} for pid, name in sorted(config.ACCENT_PRESETS.items())],
            "outline_preset_override_ids": sorted(config.ACCENT_PRESET_OVERRIDE_TARGETS),
        }

    def _marquee_dials_status():
        return {"brightness": state.marquee_brightness, "speed": state.marquee_speed,
                "depth": state.marquee_depth, "off": state.marquee_off,
                "speed_range": list(config.MARQUEE_SPEED_RANGE)}

    @app.post("/api/marquee/dials/set")
    def marquee_dials_set(body: MarqueeDialsSet):
        # Marquee DJ-dance brightness/speed/depth/off (2026-10-05) -- saved
        # per song as exceptions, like the lower-marquee checkbox.
        lo, hi = config.MARQUEE_SPEED_RANGE
        if body.brightness is not None:
            state.marquee_brightness = max(0, min(100, body.brightness))
        if body.speed is not None:
            state.marquee_speed = max(lo, min(hi, body.speed))
        if body.depth is not None:
            state.marquee_depth = max(0, min(100, body.depth))
        if body.off is not None:
            state.marquee_off = body.off
        light_prefs_engine.mark_dirty()
        return {"ok": True, "marquee_dials": _marquee_dials_status()}

    @app.post("/api/dmx/speed/set")
    def dmx_speed_set(body: DmxSpeedSet):
        # DMX uplight pattern at full / 1/2 / 1/4 of the song's tempo
        # (2026-10-08) -- saved per song as an exception, like the marquee dials.
        if body.div not in config.DMX_SPEED_DIVISORS:
            return {"ok": False, "error": f"div must be one of {list(config.DMX_SPEED_DIVISORS)}"}
        state.dmx_speed_div = body.div
        light_prefs_engine.mark_dirty()
        return {"ok": True, "speed_div": state.dmx_speed_div}

    @app.post("/api/panel-leds/fx")
    def panel_leds_fx_set(body: BoolSet):
        # Arcade-button LED animation during music play (2026-10-09,
        # drivers/panel_led_engine.py) -- saved per song as an exception
        # ("off"); every new song starts with it on. Press feedback is
        # never turned off by this.
        state.panel_leds_fx = body.enabled
        light_prefs_engine.mark_dirty()
        return {"ok": True, "panel_leds_fx": state.panel_leds_fx}

    @app.post("/api/marquee/locate")
    def marquee_locate():
        # Calibration overlay for the bounce patterns' center points.
        state.marquee_locate_until = time.time() + config.MARQUEE_LOCATE_SECONDS
        return {"ok": True, "seconds": config.MARQUEE_LOCATE_SECONDS}

    @app.post("/api/marquee/blank-lower/set")
    def marquee_blank_lower_set(body: BoolSet):
        state.blank_lower_marquees = body.enabled
        light_prefs_engine.mark_dirty()  # saves this song's exception (or clears it) with its other look prefs
        return {"ok": True, "blank_lower_marquees": state.blank_lower_marquees}

    @app.post("/api/accent/sound/set")
    def accent_sound_set(body: BoolSet):
        state.accent_sound_enabled = body.enabled
        return {"ok": True, "accent_sound_enabled": state.accent_sound_enabled}

    # Outline-strip "disconnect" toggle (2026-09-25): lets the operator
    # stop the show from sending the outline board anything at all (auto
    # per-song sync, grading flash, manual bring-up buttons) while the rest
    # of the show keeps running -- see accent_engine.set_orchestrator_
    # enabled()'s docstring for why this goes through a dedicated setter
    # rather than writing state.accent_orchestrator_enabled directly.
    # Point is to free the board up for live preset design straight from
    # WLED's own app while music plays, without this app fighting for it.
    @app.post("/api/accent/orchestrator/set")
    def accent_orchestrator_set(body: BoolSet):
        accent_engine.set_orchestrator_enabled(body.enabled)
        return {"ok": True, "orchestrator_enabled": state.accent_orchestrator_enabled}

    # Live per-song outline preset pick (2026-09-25) -- -1 = back to the raw
    # effect/color look. Marked dirty like the other live DJ-look controls
    # so it's saved to this track's light_prefs row; it resets to none on
    # the next track (light_prefs_engine.apply_prefs_for()) unless that
    # track has its own.
    @app.post("/api/accent/preset/set")
    def accent_preset_set(body: AccentPresetSet):
        if body.preset_id != light_prefs_engine.NO_LOOK and body.preset_id not in config.ACCENT_PRESETS:
            return {"ok": False, "error": f"unknown preset {body.preset_id}"}
        state.accent_preset_id = body.preset_id
        if body.color_index is not None:
            state.accent_preset_color_index = max(-1, min(len(config.DJ_COLOR_PALETTE) - 1, body.color_index))
        light_prefs_engine.mark_dirty()
        return {"ok": True, "accent_preset_id": state.accent_preset_id,
                "accent_preset_color_index": state.accent_preset_color_index}

    @app.post("/api/accent/speed/set")
    def accent_speed_set(body: AccentSpeedSet):
        state.accent_speed = max(0, min(255, body.speed))
        light_prefs_engine.mark_dirty()
        return {"ok": True, "accent_speed": state.accent_speed}

    # Live master-brightness dimmer (2026-09-25); saved per song like
    # accent_speed above since 2026-09-28. Applies whether
    # the board is currently showing a raw effect or a preset (see
    # accent_engine.py::sync_to_show_state()'s independent brightness check).
    @app.post("/api/accent/brightness/set")
    def accent_brightness_set(body: AccentBrightnessSet):
        state.accent_brightness = max(0, min(255, body.brightness))
        light_prefs_engine.mark_dirty()
        return {"ok": True, "accent_brightness": state.accent_brightness}

    # Relay hardware bring-up/test (2026-08-23): fires the same one-shot
    # pulse_channel() the live BIG WIN trigger uses, but standalone -- lets
    # the relay block's DMX addressing/wiring be verified directly from the
    # web remote instead of needing to play a full trivia round to a
    # correct answer just to prove a relay clicks.
    @app.post("/api/dmx/relay1-test")
    def dmx_relay1_test():
        print("[WEB REMOTE] Test Relay 1 requested via web remote.")
        dmx.pulse_channel(config.RELAY1_CHANNEL, 255, config.RELAY_PULSE_SECONDS)
        return {"ok": True}

    @app.post("/api/dmx/relay2-test")
    def dmx_relay2_test():
        print("[WEB REMOTE] Test Relay 2 requested via web remote.")
        dmx.pulse_channel(config.RELAY2_CHANNEL, 255, config.RELAY_PULSE_SECONDS)
        return {"ok": True}

    @app.post("/api/dmx/relay3-test")
    def dmx_relay3_test():
        print("[WEB REMOTE] Test Relay 3 requested via web remote.")
        dmx.pulse_channel(config.RELAY3_CHANNEL, 255, config.RELAY_PULSE_SECONDS)
        return {"ok": True}

    # USB relay board test (2026-09-18) -- a SEPARATE physical board from
    # the 3-channel DMX relay block above (drivers/relay_engine.py, its own
    # CH340 USB-serial link, not part of the DMX universe). 4 channels only
    # (config.USB_RELAY_CHANNEL_COUNT) -- corrected from an earlier 8-channel
    # LCUS-8 assumption that never matched the real hardware. Fires
    # relay_engine.pulse() directly, same "verify a channel without needing
    # to play out a full round" reasoning as the DMX relay test above.
    @app.post("/api/usb-relay/test-1")
    def usb_relay_test_1():
        print("[WEB REMOTE] Test USB Relay 1 requested via web remote.")
        relay_engine.pulse(1)
        return {"ok": True}

    @app.post("/api/usb-relay/test-2")
    def usb_relay_test_2():
        print("[WEB REMOTE] Test USB Relay 2 requested via web remote.")
        relay_engine.pulse(2)
        return {"ok": True}

    @app.post("/api/usb-relay/test-3")
    def usb_relay_test_3():
        print("[WEB REMOTE] Test USB Relay 3 requested via web remote.")
        relay_engine.pulse(3)
        return {"ok": True}

    @app.post("/api/usb-relay/test-4")
    @app.post("/api/honk")
    def usb_relay_test_4(super_blast: bool = False):
        """Channel 4 is the duck-call blower (2026-10-18): a plain short pulse
        neither honks nor is kind to the contacts, so the test runs the real
        honk pattern (?super_blast=true: the lost-Simon blast), with its
        safety caps and cooldown."""
        from drivers import honk_engine
        print("[WEB REMOTE] Test honk requested via web remote.")
        ok, msg = honk_engine.honk("(test button)", super_blast=super_blast)
        return {"ok": ok, "message": msg}

    @app.get("/api/dmx/head-status")
    def dmx_head_status():
        # Read-only diagnostic (2026-10-05): the moving head's 14 channels as
        # last rendered, so "is it us or the fixture?" can be answered
        # without a DMX tester.
        base = config.DMX_HEAD_BASE_CHANNEL
        return {
            "dmx_active": dmx.active,
            "port": dmx.port,
            "base": base,
            "channels": list(dmx.dmx_data[base:base + 14]),
        }

    @app.get("/api/blackout")
    def blackout_status():
        return {"active": state.blackout_active}

    @app.get("/api/pause")
    def pause_status():
        return {"paused": state.show_paused}

    @app.post("/api/pause/toggle")
    def pause_toggle():
        # Admin pause/resume: music + show clock held, lights stay on.
        from drivers import blackout_engine
        paused = blackout_engine.toggle_pause()
        print(f"[WEB REMOTE] Show {'PAUSED' if paused else 'RESUMED'}.")
        return {"paused": paused}

    @app.post("/api/blackout/toggle")
    def blackout_toggle():
        # Admin instant blackout/mute -- see drivers/blackout_engine.py.
        from drivers import blackout_engine
        active = blackout_engine.toggle()
        print(f"[WEB REMOTE] Blackout {'ON' if active else 'OFF'}.")
        return {"ok": True, "active": active}

    @app.get("/api/audio/mono")
    def audio_mono_status():
        from audio import mono_mode
        return {"mono": mono_mode.enabled()}

    @app.post("/api/audio/mono/toggle")
    def audio_mono_toggle():
        # Music-only mono downmix for a single-speaker setup -- audio/mono_mode.py.
        from audio import mono_mode
        on = mono_mode.set_enabled(not mono_mode.enabled())
        print(f"[WEB REMOTE] Music mono {'ON' if on else 'OFF'}.")
        return {"ok": True, "mono": on}

    @app.post("/api/dmx/head-hold")
    def dmx_head_hold(body: DmxHeadHold):
        # Calibration aid: parks the head at a raw pan/tilt (0-255, None =
        # configured center) for `seconds`; seconds <= 0 releases it.
        from drivers import dmx_head
        dmx_head.hold(body.pan, body.tilt, body.seconds)
        print(f"[WEB REMOTE] DMX head hold: pan={body.pan} tilt={body.tilt} for {body.seconds}s")
        return {"ok": True, "pan": body.pan, "tilt": body.tilt, "seconds": body.seconds}

    @app.post("/api/dmx/head-spin")
    def dmx_head_spin():
        from drivers import dmx_head
        dmx_head.spin()
        print("[WEB REMOTE] DMX head spin requested.")
        return {"ok": True}

    @app.post("/api/dmx/raw-set")
    def dmx_raw_set(body: RawDmxSet):
        # Bare channel/value injection for hardware bring-up (2026-08-23) --
        # unlike pulse_channel() above, this is a direct, PERSISTENT
        # dmx.set_channel() write with no auto-off timer, so a value holds
        # until explicitly changed again. Nothing else in this app's
        # per-frame render path ever touches channels beyond the 176-channel
        # fixture rig (dmx.blackout() is the only thing that would clear
        # it, and that's only called on connect/app-shutdown), so this is
        # safe to use for probing exactly one channel at a time without the
        # fixture rig or anything else stomping it mid-test.
        if not (1 <= body.channel <= 512):
            return {"ok": False, "error": "channel must be 1-512"}
        value = max(0, min(255, int(body.value)))
        print(f"[WEB REMOTE] Raw DMX set: channel {body.channel} = {value}")
        dmx.set_channel(body.channel, value)
        return {"ok": True, "channel": body.channel, "value": value}

    # Simon hardware bring-up/test (2026-09-11): drivers/simon_hardware.py
    # backs the physical arcade buttons + LEDs wired straight to the Pi's
    # GPIO header -- separate from drivers/simon_engine.py's existing
    # joystick-driven pad simulation. Same "prove the wiring works" role
    # as the DMX relay test buttons above, just over GPIO. status is
    # polled by the Advanced panel's test section while it's open; led-test
    # is a one-shot pulse per color.
    @app.get("/api/simon-hw/status")
    def simon_hw_status():
        return {
            "ok": True,
            "available": simon_hardware.available(),
            "buttons": simon_hardware.read_buttons(),
        }

    # The four arcade buttons from a phone (2026-11-11, /buttons): for a Pi
    # with no buttons wired -- the practice rig. Presses go in at the same
    # place the GPIO buttons are read, so every mode treats them alike.
    @app.get("/buttons")
    def buttons_page():
        return FileResponse(_BUTTONS_HTML_PATH)

    @app.post("/api/arcade/button")
    def arcade_button(body: ArcadeButton):
        return {"ok": simon_hardware.virtual_press(body.color, body.down)}

    @app.get("/api/arcade/state")
    def arcade_state():
        return {"ok": True, "leds": simon_hardware.led_states(), "buttons": simon_hardware.read_buttons()}

    @app.post("/api/simon-hw/led-test")
    def simon_hw_led_test(body: SimonHwLedTest):
        fired = simon_hardware.pulse_led(body.color)
        return {"ok": fired, "color": body.color,
                "reason": None if fired else "GPIO unavailable or unknown color."}

    # Outline-strip (accent) manual effect control (2026-09-12):
    # drivers/accent_engine.py -- the third ESP32's serial link only
    # supports preset/effect switching (see that module's docstring for
    # why), so the bring-up control here is a single "step to next
    # effect" button rather than the free-form raw injection the DMX
    # test above allows.
    @app.get("/api/accent/status")
    def accent_status():
        return {"ok": True, "available": accent_engine.available(),
                "current_effect": accent_engine.current_effect(),
                "orchestrator_enabled": state.accent_orchestrator_enabled}

    @app.post("/api/accent/next-effect")
    def accent_next_effect():
        fx = accent_engine.next_effect()
        return {"ok": fx is not None, "effect": fx}

    # Per-song theme sync + movie-chase artist testing (2026-09-15):
    # accent_engine.sync_to_show_state() runs automatically every frame
    # from main.py, following the current DJ color/theme (or Price Game
    # white-out) with no operator action needed -- these two routes are
    # only for manually forcing the "movie marquee" Theater Chase effect
    # to evaluate it directly, per the operator's own request to see the
    # system's visual capabilities before deciding how it fits into the
    # normal rotation. resume-auto hands control back to the per-song sync.
    @app.post("/api/accent/movie-chase")
    def accent_movie_chase(body: AccentMovieChase):
        ok = accent_engine.set_movie_chase(all_panels=body.all_panels)
        return {"ok": ok}

    @app.post("/api/accent/resume-auto")
    def accent_resume_auto():
        accent_engine.resume_auto_sync()
        return {"ok": True}

    # ------------------------------------------
    # JOY ASSIGN (2026-08-20): drivers/joystick_bindings.py backs all of
    # this -- see its module docstring for the architecture (per-action
    # remapping + generalized combos, press-to-bind capture consumed by
    # inputs/gamepad.py's JOYBUTTONDOWN handler).
    # ------------------------------------------
    @app.get("/api/joystick/bindings")
    def joystick_bindings_get():
        return {
            "ok": True,
            "actions": joystick_bindings.all_bindings(),
            "combos": joystick_bindings.combos(),
            "combo_targets": joystick_bindings.combo_target_choices(),
            "capture_armed": joystick_bindings.capture_is_armed(),
            "profiles": joystick_bindings.list_profiles(),
            "active_profile": joystick_bindings.active_profile_name(),
            "cpu_temp_trigger": joystick_bindings.cpu_temp_trigger(),
        }

    @app.post("/api/joystick/unbind")
    def joystick_unbind(body: JoystickUnbind):
        ok = joystick_bindings.unbind_action(body.action_id)
        return {"ok": ok, "reason": None if ok else "Unknown action id."}

    @app.post("/api/joystick/profiles/save")
    def joystick_profile_save(body: JoystickProfileName):
        ok, reason = joystick_bindings.save_profile(body.name)
        return {"ok": ok, "reason": reason}

    @app.post("/api/joystick/profiles/load")
    def joystick_profile_load(body: JoystickProfileName):
        ok, reason = joystick_bindings.load_profile(body.name)
        return {"ok": ok, "reason": reason}

    @app.post("/api/joystick/profiles/delete")
    def joystick_profile_delete(body: JoystickProfileName):
        ok, reason = joystick_bindings.delete_profile(body.name)
        return {"ok": ok, "reason": reason}

    @app.post("/api/joystick/capture/start")
    def joystick_capture_start():
        joystick_bindings.start_capture()
        return {"ok": True}

    @app.post("/api/joystick/capture/cancel")
    def joystick_capture_cancel():
        joystick_bindings.cancel_capture()
        return {"ok": True}

    @app.get("/api/joystick/capture/poll")
    def joystick_capture_poll():
        # Polled by the Joy Assign page every few hundred ms while waiting
        # for a press -- returns (and consumes) the captured button the
        # instant inputs/gamepad.py's JOYBUTTONDOWN handler sees one while
        # capture mode is armed. Auto-clears on read so a stale result
        # can't be picked up twice.
        button = joystick_bindings.capture_result()
        if button is not None:
            joystick_bindings.clear_capture_result()
        return {"ok": True, "captured": button is not None, "button": button,
                "armed": joystick_bindings.capture_is_armed()}

    @app.post("/api/joystick/bind")
    def joystick_bind(body: JoystickBind):
        ok = joystick_bindings.set_binding(body.action_id, body.button)
        return {"ok": ok, "reason": None if ok else "Unknown action id."}

    @app.post("/api/joystick/combo")
    def joystick_combo_create(body: JoystickComboCreate):
        ok, result = joystick_bindings.add_combo(
            body.label, body.buttons, body.hold_seconds, body.fires, body.modes)
        if ok:
            return {"ok": True, "combo_id": result}
        return {"ok": False, "reason": result}

    @app.post("/api/joystick/combo/rebind")
    def joystick_combo_rebind(body: JoystickComboRebind):
        ok, reason = joystick_bindings.update_combo(body.combo_id, body.buttons, body.hold_seconds)
        return {"ok": ok, "reason": reason}

    @app.post("/api/joystick/combo/delete")
    def joystick_combo_delete(body: JoystickComboDelete):
        ok, reason = joystick_bindings.delete_combo(body.combo_id)
        return {"ok": ok, "reason": reason}

    @app.post("/api/joystick/reset")
    def joystick_reset():
        joystick_bindings.reset_to_defaults()
        return {"ok": True}

    @app.post("/api/joystick/cpu-temp-trigger")
    def joystick_cpu_temp_trigger_set(body: JoystickCpuTempTrigger):
        joystick_bindings.set_cpu_temp_trigger(body.buttons)
        return {"ok": True}

    @app.post("/api/idle/theme")
    def idle_theme_set(body: IdleThemeSet):
        """Switches the idle-animation theme (panels 3-6's dot/line/critter
        pool stays available under any theme; this picks which themed set
        -- Halloween/Birthday/Question Marks -- layers on top, see
        graphics/animations.py::IDLE_THEMES). Rejects anything not in
        config.IDLE_ANIMATION_THEMES rather than silently falling back, so a
        typo'd request tells the caller it did nothing instead of quietly
        picking the default.

        deal_panel_animations() is called here, synchronously, so the
        change is visible on the very next rendered frame -- not deferred
        to the next track like a normal re-deal."""
        if body.theme not in config.IDLE_ANIMATION_THEMES:
            return JSONResponse(
                {"ok": False, "error": f"unknown theme {body.theme!r}",
                 "valid": config.IDLE_ANIMATION_THEMES},
                status_code=400,
            )
        # The general theme; a song's own / slow-fast theme still wins for
        # that song (drivers/light_prefs_engine.py::resolve_idle_theme).
        from drivers import light_prefs_engine
        state.idle_theme_base = body.theme
        light_prefs_engine.apply_idle_theme_for(state.factoid_track_key)
        deal_panel_animations()
        return {"ok": True, "theme": state.idle_theme_base, "showing": state.idle_theme}

    @app.post("/api/idle/td-demo")
    def idle_td_demo():
        """PLAY TECHNICAL DREAMS DEMO: the whole four-panel demo once, now
        (graphics/technical_dreams.py), whatever the theme."""
        from graphics import technical_dreams
        if state.mode != state.MODE_DJ:
            return {"ok": False, "error": "only in music mode (no question up)"}
        return {"ok": True, "seconds": round(technical_dreams.play_full_demo())}

    def _song_theme_status():
        from drivers import light_prefs_engine
        key = state.factoid_track_key
        prefs = light_prefs_engine.get_prefs_for(key) if key else None
        return {"ok": True, "track_key": key, "saved": (prefs or {}).get("idle_theme", ""),
                "energy": (prefs or {}).get("energy", ""), "showing": state.idle_theme,
                "decade": light_prefs_engine.decade_for(key) if key else None,
                "by_decade": config.IDLE_THEME_BY_DECADE,
                "source": state.idle_theme_source, "general": state.idle_theme_base,
                "auto": state.idle_theme_auto, "themes": config.IDLE_ANIMATION_THEMES,
                "by_energy": config.IDLE_THEME_BY_ENERGY}

    @app.get("/api/song-theme")
    def song_theme_get():
        """Panels 3-6 theme for the song playing now, and why."""
        return _song_theme_status()

    @app.post("/api/song-theme")
    def song_theme_set(body: SongThemeSet):
        """Remote's "Theme for this song" -- saved per song (exception only)."""
        from drivers import light_prefs_engine
        key = state.factoid_track_key
        if not key:
            return {"ok": False, "error": "no song identified yet"}
        try:
            light_prefs_engine.save_song_theme(key, body.theme)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        light_prefs_engine.apply_idle_theme_for(key)
        return _song_theme_status()

    @app.post("/api/idle/auto-theme")
    def idle_auto_theme(body: AutoThemeSet):
        """Slow songs -> Love, fast songs -> Technical Dreams (on/off)."""
        from drivers import light_prefs_engine
        state.idle_theme_auto = body.on
        light_prefs_engine.apply_idle_theme_for(state.factoid_track_key)
        return _song_theme_status()

    @app.get("/api/idle/td-text")
    def idle_td_text_get():
        from graphics import technical_dreams
        return {"ok": True, **technical_dreams.get_texts()}

    @app.post("/api/idle/td-text")
    def idle_td_text_set(body: TdTextSet):
        """Technical Dreams headline + scroller text (blank = default)."""
        from graphics import technical_dreams
        return {"ok": True, **technical_dreams.set_texts(body.headline, body.scroller)}

    @app.post("/api/idle/td-demo/stop")
    def idle_td_demo_stop():
        from graphics import technical_dreams
        technical_dreams.stop()
        return {"ok": True}

    @app.get("/api/tokens")
    def tokens():
        input_tokens, output_tokens, total = token_tracker.get_totals()
        return {"input_tokens": input_tokens, "output_tokens": output_tokens, "total_tokens": total}

    @app.get("/api/branding/current")
    def branding_current():
        # Real-Time Web Remote Branding Controller: lets the remote page
        # pre-fill its edit box with whatever's currently showing (live
        # edit, cached URL fetch, or the empty default).
        return {"text": branding_engine.get_current_text()}

    @app.post("/api/branding/set")
    def branding_set(body: BrandingSet):
        branding_engine.set_current_text(body.text)
        return {"ok": True, "text": branding_engine.get_current_text()}

    @app.get("/api/announcement-text/current")
    def announcement_text_current():
        # Per-file caption table (2026-08-10 redesign): "Last Announcement
        # Text" always reads/writes whichever file most recently played
        # (state.last_announcement_filename), not one global value --
        # filename included so the operator page can label the field with
        # which specific clip they're editing.
        filename = state.last_announcement_filename
        return {"filename": filename, "text": announcement_engine.get_text_for(filename)}

    @app.post("/api/announcement-text/set")
    def announcement_text_set(body: AnnouncementTextSet):
        filename = state.last_announcement_filename
        announcement_engine.set_text_for(filename, body.text)
        return {"ok": True, "filename": filename, "text": announcement_engine.get_text_for(filename)}

    @app.get("/api/gamepad/status")
    def gamepad_status():
        # Backs the Virtual Gamepad panel's toggle labels/enable-state --
        # no hardware gamepad to read this off of, so the remote polls it.
        mode_name = {
            state.MODE_DJ: "DJ",
            state.MODE_GAME: "GAME",
            state.MODE_SPACE_INVADERS: "SPACE_INVADERS",
        }.get(state.mode, "DJ")
        return {
            "mode": mode_name,
            "ai_suppressed": state.ai_suppressed,
            "auto_dj_enabled": state.auto_dj_enabled,
            # the operator's settings; an intermission holds all three off without changing them
            "auto_announce_enabled": state.auto_announce_setting,
            "auto_advance_after_quiz": state.auto_advance_after_quiz,
            "autoadv_linger_pct": state.autoadv_linger_pct,
            "sfx_enabled": state.sfx_setting,
            "sweepers_enabled": state.sweepers_setting,
            "sound_held_for_intermission": state.sound_held_for_intermission,
            "questions_suppressed": state.questions_suppressed,
            "dmx_hold": _dmx_hold_status(),
            "quiz_player_count": len(state.quiz_players),
            "round_roster": _build_round_roster(admin=True),
            "game_win_score": state.game_win_score,
            "intermission_minutes": state.intermission_minutes,
            "music_volume": state.music_volume,
            "intermission_active": state.intermission_active,
            "intermission_paused": state.intermission_paused,
            "intermission_remaining_seconds": win_sequence_engine.get_intermission_remaining_seconds(time.time()),
            "show_phase": state.show_phase,
            "opening_stage": show_engine.opening_stage(),
            "practice_next": show_engine.practice_next(),
            "after_practice": show_engine.after_practice_next(),
            "practice_ducked": show_engine.practice_ducked(),
            "practice_song": list(config.PRACTICE_SONG),   # host's reminder on the remote (2026-12-07)
            "night": show_engine.night_view(),
            "show_selected": state.show_selected,
            "show_running": show_runner.running_name(),
            "show_mode": show_runner.mode(),
            "show_background": state.show_background,
            "show_spin_active": state.show_spin_active,
            "net_health": net_health_engine.snapshot(),
        }

    @app.post("/api/game/price-game")
    def game_price_game():
        """"PLAY PRICE GAME" button (2026-08-12): the reliable, local-CSV-
        bank path (drivers/price_bank_engine.py) -- calls the exact same
        handler physical Btn6 uses, NOT the old AI-armed
        force_game_mode("price_game") path above, which only works if the
        AI happened to already tag the current track's era. This one never
        fails into a fallback question or silently does nothing."""
        from inputs.gamepad import handle_quiz_gate_button
        if state.mode != state.MODE_DJ:
            return {"ok": False, "reason": "Already in Game Mode."}
        if state.intermission_active:
            return {"ok": False, "reason": "Can't start during intermission."}
        handle_quiz_gate_button()
        return {"ok": True}

    @app.get("/api/category/list")
    def category_list():
        return {"ok": True, "categories": category_round_engine.available_categories(),
                "active": state.category_round, "auto": state.category_auto,
                "default_songs": config.CATEGORY_ROUND_SONGS}

    class CategoryStart(BaseModel):
        key: str
        songs: int | None = None

    @app.post("/api/category/start")
    def category_start(body: CategoryStart):
        ok, message = category_round_engine.start(body.key, body.songs)
        return {"ok": ok, "message": message, "active": state.category_round}

    @app.post("/api/category/stop")
    def category_stop():
        category_round_engine.stop("stopped by the operator")
        return {"ok": True, "active": None}

    class CategoryAuto(BaseModel):
        on: bool

    @app.post("/api/category/auto")
    def category_auto_set(body: CategoryAuto):
        state.category_auto = bool(body.on)
        return {"ok": True, "auto": state.category_auto}

    @app.post("/api/game/win-score")
    def game_win_score_set(body: WinScoreSet):
        state.game_win_score = max(1, int(body.score))
        print(f"[WEB REMOTE] Game win score -> {state.game_win_score}")
        return {"ok": True, "game_win_score": state.game_win_score}

    @app.post("/api/game/intermission-minutes")
    def intermission_minutes_set(body: IntermissionMinutesSet):
        state.intermission_minutes = max(1, int(body.minutes))
        print(f"[WEB REMOTE] Intermission length -> {state.intermission_minutes} minute(s)")
        return {"ok": True, "intermission_minutes": state.intermission_minutes}

    # ------------------------------------------
    # TRIVIA NIGHT SHOW FLOW (2026-08-13): Setup / Countdown / Stop / New
    # Game. See drivers/show_engine.py for the phase machine these drive.
    # ------------------------------------------
    def _apply_show_setup(body):
        """Setup page: these game settings are saved into the chosen show
        (drivers/show_library.py), which the start then runs."""
        show = show_engine.resolve_show(body.show_name or None)
        show_library.update(show["name"], {"settings": {
            "win_score": max(1, int(body.win_score)),
            "intermission_minutes": max(1, int(body.intermission_minutes)),
            "exclude_explicit": bool(body.exclude_explicit),
            "exclude_slow_dance": bool(body.exclude_slow_dance),
            "exclude_never_charted": bool(body.exclude_never_charted),
            "allowed_genres": [g for g in body.allowed_genres if g in config.MUSIC_GENRES],
        }})
        state.show_selected = show["name"]
        state.show_final_round_number = (
            max(1, int(body.rounds_estimate))
            if body.auto_final_round and body.rounds_estimate else None
        )

    def _dmx_hold_status():
        return {"enabled": state.show_dmx_hold,
                "override_color": state.show_dmx_hold_override_color,
                "color_index": state.show_dmx_hold_color_index,
                "brightness": state.show_dmx_hold_brightness}

    @app.post("/api/show/dmx-hold")
    def show_dmx_hold_set(body: DmxHoldSet):
        if body.enabled is not None:
            state.show_dmx_hold = body.enabled
        if body.override_color is not None:
            state.show_dmx_hold_override_color = body.override_color
        if body.color_index is not None:
            state.show_dmx_hold_color_index = body.color_index % len(config.DJ_COLOR_PALETTE)
        if body.brightness is not None:
            state.show_dmx_hold_brightness = max(0, min(100, body.brightness))
        import state as _state_mod
        _state_mod.save_dmx_hold(state)    # 2026-12-11: survives restarts too
        print(f"[WEB REMOTE] DMX hold -> {_dmx_hold_status()}")
        return {"ok": True, **_dmx_hold_status()}

    @app.get("/api/show/status")
    def show_status():
        now = time.time()
        countdown_remaining = (
            max(0.0, state.show_scheduled_start_at - now)
            if state.show_phase == "countdown" else 0.0
        )
        return {
            "show_phase": state.show_phase,
            "countdown_remaining_seconds": countdown_remaining,
            "scheduled_start_at": state.show_scheduled_start_at,
            "game_win_score": state.game_win_score,
            "intermission_minutes": state.intermission_minutes,
            "exclude_explicit": state.show_exclude_explicit,
            "exclude_slow_dance": state.show_exclude_slow_dance,
            "exclude_never_charted": state.show_exclude_never_charted,
            "allowed_genres": state.show_allowed_genres,
            "allowed_decades": state.show_allowed_decades,
            "music_decades": [{"value": d, "label": config.MUSIC_DECADE_LABELS.get(d, d)} for d in config.MUSIC_DECADES],
            "show_selected": state.show_selected,
            "dmx_hold": _dmx_hold_status(),
            "auto_final_round": state.show_final_round_number is not None,
            "final_round_number": state.show_final_round_number,
            "game_round_number": state.game_round_number,
            "music_genres": config.MUSIC_GENRES,
            "avg_round_minutes": config.SHOW_AVG_ROUND_MINUTES,
            "time_slider_step_minutes": config.SHOW_TIME_SLIDER_STEP_MINUTES,
            "time_slider_max_hours_ahead": config.SHOW_TIME_SLIDER_MAX_HOURS_AHEAD,
            "led_transport": led_bridge.current_transport(),
            "dmx_active": dmx.active,
            "tunnel_live": tunnel_engine.get_current_tunnel_url() != "",
            "internet_reachable": tunnel_engine.internet_reachable(),
        }

    # Network day log (2026-12-14): web/static/net.html charts drivers/net_health_engine.py's minute rows.
    @app.get("/net")
    def net_page():
        return FileResponse(os.path.join(_STATIC_DIR, "net.html"))

    @app.get("/api/net/history")
    def net_history(day: str = ""):
        days = net_health_engine.log_days()
        day = day if day in days else (days[0] if days else "")
        return {"ok": True, "day": day, "days": days, "rows": net_health_engine.log_rows(day) if day else []}

    @app.post("/api/net/continue")
    def net_continue():
        """Admin CONTINUE ANYWAY: stop holding questions for this spell of
        network trouble (drivers/net_health_engine.py)."""
        net_health_engine.override_hold()
        return {"ok": True}

    @app.post("/api/show/save-and-start-now")
    def show_save_and_start_now(body: ShowSetupSave):
        _apply_show_setup(body)
        night = [state.show_selected] + [n for n in body.night[1:] if n] if len(body.night) > 1 else None
        ok = show_engine.start_show(state.show_selected, night=night)
        return {"ok": ok}

    # Self test (2026-11-23): plays every show back to back at 0-100% linger (drivers/selftest_engine.py).
    @app.post("/api/selftest/start")
    def selftest_start(body: ShowSetupSave, lingers: str = "", teams: int = 0, slow: int = 0, only: int = 0):
        """lingers="0,60", teams=4, slow=1, only=1: a custom test (2026-11-24); none = the full test."""
        from drivers import selftest_engine
        _apply_show_setup(body)
        state.show_final_round_number = None      # the test plays each show's whole round list
        plan = {}
        steps = [max(0, min(100, int(x))) for x in lingers.split(",") if x.strip().isdigit()]
        if steps:
            plan["lingers"] = steps
        if teams > 0:
            plan["teams"] = min(15, teams)
        if slow > 0:
            plan["slow"] = min(slow, plan.get("teams", config.SELFTEST_BOT_TEAMS))
        if only:
            plan["only"] = True
        return {"ok": selftest_engine.request_start(state.show_selected, plan)}

    @app.post("/api/selftest/cliff-demo")
    def selftest_cliff_demo():
        from drivers import selftest_engine
        return {"ok": selftest_engine.request_cliff_demo()}

    @app.post("/api/selftest/stop")
    def selftest_stop():
        from drivers import selftest_engine
        return {"ok": selftest_engine.request_stop()}

    @app.post("/api/selftest/clear")
    def selftest_clear():
        from drivers import selftest_engine
        return {"ok": selftest_engine.clear_results()}

    @app.get("/api/selftest")
    def selftest_status():
        from drivers import selftest_engine
        return {"ok": True, **selftest_engine.status()}

    @app.post("/api/show/save-and-schedule")
    def show_save_and_schedule(body: ShowSchedule):
        _apply_show_setup(body)
        ok = show_engine.schedule_start(body.target_epoch)
        return {"ok": ok}

    @app.post("/api/show/start-now")
    def show_start_now():
        # Countdown page's "Start Now" -- settings were already saved by
        # save-and-schedule above; this just loads the show (BLACK)
        # immediately instead of waiting out the rest of the countdown.
        ok = show_engine.start_show(state.show_selected)
        return {"ok": ok}

    @app.post("/api/show/begin-intro")
    def show_begin_intro():
        # "BEGIN INTRO" on the remote's dark-lockdown view (2026-08-18).
        # Calls show_engine.begin_intro() directly -- the exact same call
        # inputs/gamepad.py's JOYAXISMOTION handler makes for physical
        # Joy X- during the dark phase. No-ops outside the dark phase.
        show_engine.begin_intro()
        return {"ok": True}

    @app.post("/api/show/skip-intro")
    def show_skip_intro():
        # "PLAY TRACK" on the remote's intro-lockdown view (2026-08-18).
        # Calls show_engine.skip_intro() directly -- the exact same call
        # inputs/gamepad.py's JOYAXISMOTION handler makes for physical
        # Joy X- during the intro -- rather than the general-purpose
        # transport/next route above, which just moves the DJ deck and
        # does nothing useful while the deck is silent through the intro
        # (see show_engine.begin_intro()'s docstring). No-ops outside the
        # intro phase, same as the physical control.
        show_engine.skip_intro()
        return {"ok": True}

    class RestartIntroBody(BaseModel):
        play: bool = True

    @app.post("/api/show/restart-intro")
    def show_restart_intro(body: RestartIntroBody):
        # RESTART INTRO / BACK TO BEGIN on the intro screen (2026-12-13).
        ok = show_engine.restart_intro(play=body.play)
        return {"ok": ok}

    class PracticeDuckBody(BaseModel):
        on: bool = True

    @app.post("/api/show/practice-duck")
    def show_practice_duck(body: PracticeDuckBody):
        # LOWER VOLUME under SPIN THE WHEEL (2026-12-07): the practice song drops to ~40% while the
        # host talks; pressed again it comes back up. The wheel / first song clears it anyway.
        return {"ok": True, "ducked": show_engine.set_practice_duck(body.on)}

    @app.post("/api/show/abort-countdown")
    def show_abort_countdown():
        ok = show_engine.abort_schedule()
        return {"ok": ok}

    @app.post("/api/show/stop")
    def show_stop():
        ok = show_engine.stop_game_now()
        return {"ok": ok, "reason": None if ok else "No show is running."}

    @app.post("/api/show/back-to-menu")
    def show_back_to_menu():
        # Admin full reset (2026-10-17): stop everything, panel menu back up.
        show_engine.back_to_menu()
        return {"ok": True}

    def _price_round_card():
        try:
            from drivers import round_engine
            return round_engine.price_round_card()
        except Exception:
            return None


    def _night_board():
        """Every team's NIGHT total (all rounds + solo challenges), for the phones' intermission."""
        from drivers import player_profile
        rows = sorted(((pid, p, state.show_cumulative_scores.get(pid, 0) + p.get("score", 0))
                       for pid, p in state.quiz_players.items() if not p.get("idle")),
                      key=lambda r: r[2], reverse=True)
        return [{"player_id": pid, "rank": i + 1, "score": night,
                 "name": p.get("name") or p.get("initials", "???"),
                 "emoji": p.get("emoji") or player_profile.DEFAULT_EMOJI,
                 "avatar_color": p.get("avatar_color", state.AVATAR_COLORS[0])}
                for i, (pid, p, night) in enumerate(rows[:12]) if night > 0]

    def _solo_view():
        try:
            from drivers import solo_challenge
            return solo_challenge.public_view()
        except Exception:
            return None

    def _medley_default_clips():
        try:
            from drivers import medley_engine
            return int(medley_engine.options().get("songs") or config.MEDLEY_DEFAULT_SONGS)
        except Exception:
            return config.MEDLEY_DEFAULT_SONGS

    class SoloStart(BaseModel):
        player_id: str
        challenge: str = "simon"

    @app.get("/api/solo/status")
    def solo_status():
        from drivers import solo_challenge
        return solo_challenge.status()

    @app.post("/api/solo/start")
    def solo_start(body: SoloStart):
        # Solo challenge (drivers/solo_challenge.py): the host picks the team; all or nothing +/-1500.
        from drivers import solo_challenge
        ok, msg = solo_challenge.start(body.challenge, body.player_id)
        return {"ok": ok, "message": msg}

    # Tipsy Simon host panel (2026-12-13): web/static/simon.html -- the team at the controls + NEW PLAYER?
    @app.get("/simon")
    def simon_page():
        return FileResponse(_SIMON_HTML_PATH)

    @app.get("/api/solo/simon/host")
    def solo_simon_host():
        from drivers import simon_round, solo_challenge
        v = solo_challenge.public_view()
        teams = [{"player_id": pid, "name": solo_challenge.team_name(pid),
                  "night": solo_challenge.night_score(pid)}
                 for pid, p in state.quiz_players.items() if not p.get("idle")]
        teams.sort(key=lambda t: t["name"].lower())
        return {"ok": True, "game": simon_round.view(), "view": v if (v or {}).get("kind") == "points" else None,
                "teams": teams}

    class SimonTeam(BaseModel):
        player_id: str = ""

    @app.post("/api/solo/simon/team")
    def solo_simon_team(body: SimonTeam):
        from drivers import simon_round
        if body.player_id and body.player_id not in state.quiz_players:
            return {"ok": False, "message": "That team isn't playing tonight."}
        msg = simon_round.set_team(body.player_id)
        return {"ok": bool(msg), "message": msg or "Tipsy Simon isn't running."}

    class SimonAnswer(BaseModel):
        yes: bool

    @app.post("/api/solo/simon/answer")
    def solo_simon_answer(body: SimonAnswer):
        from drivers import simon_round
        ok = simon_round.answer(body.yes, "host panel")
        return {"ok": ok, "message": "" if ok else "NEW PLAYER? isn't up yet."}

    class CliffGuess(BaseModel):
        year: int
        actual: Optional[int] = None

    @app.post("/api/solo/cliff/guess")
    def solo_cliff_guess(body: CliffGuess):
        from drivers import cliffhanger_engine
        ok, msg = cliffhanger_engine.guess(body.year, body.actual)
        return {"ok": ok, "message": msg}

    @app.get("/cliff")
    def cliff_page():
        # Simple Cliffhanger host page: the year box, SUBMIT, BACK. Never shows the answer.
        return FileResponse(_CLIFF_HTML_PATH)

    @app.get("/api/solo/cliff/host")
    def solo_cliff_host():
        from drivers import cliffhanger_engine, solo_challenge
        v = solo_challenge.public_view()
        return {"ok": True, "cliff": cliffhanger_engine.host_view(), "team": (v or {}).get("team", ""),
                "pregame": cliffhanger_engine.pregame_view(), "auto": cliffhanger_engine.auto_host()}

    class CliffAuto(BaseModel):
        on: bool

    @app.post("/api/solo/cliff/auto")
    def solo_cliff_auto(body: CliffAuto):
        from drivers import cliffhanger_engine
        return {"ok": True, "on": cliffhanger_engine.set_auto_host(body.on)}

    # Cliffhanger round pregame (2026-11-22): /cliff's pregame control panel.
    @app.post("/api/solo/cliff/pregame/fade")
    def solo_cliff_pregame_fade():
        from drivers import cliffhanger_engine
        ok, msg = cliffhanger_engine.pregame_fade()
        return {"ok": ok, "message": msg}

    @app.post("/api/solo/cliff/pregame/raise")
    def solo_cliff_pregame_raise():
        from drivers import cliffhanger_engine
        ok, msg = cliffhanger_engine.pregame_raise()
        return {"ok": ok, "message": msg}

    class CliffBegin(BaseModel):
        player_id: str = ""

    @app.post("/api/solo/cliff/pregame/begin")
    def solo_cliff_pregame_begin(body: CliffBegin):
        from drivers import cliffhanger_engine
        ok, msg = cliffhanger_engine.pregame_begin(body.player_id)
        return {"ok": ok, "message": msg}

    # Silence + START SONG (2026-11-29): each song waits for START SONG, plays 15 s, then is cut.
    @app.post("/api/solo/cliff/start-song")
    def solo_cliff_start_song():
        from drivers import cliffhanger_engine
        ok, msg = cliffhanger_engine.start_song()
        return {"ok": ok, "message": msg}

    @app.post("/api/solo/cliff/cut-song")
    def solo_cliff_cut_song():
        from drivers import cliffhanger_engine
        ok, msg = cliffhanger_engine.cut_song()
        return {"ok": ok, "message": msg}

    @app.post("/api/solo/cliff/next")
    def solo_cliff_next():
        from drivers import cliffhanger_engine
        ok, msg = cliffhanger_engine.next_song()
        return {"ok": ok, "message": msg}

    @app.post("/api/solo/cliff/reroll")
    def solo_cliff_reroll():
        from drivers import cliffhanger_engine
        return {"ok": cliffhanger_engine.reroll()}

    @app.post("/api/solo/cancel")
    def solo_cancel():
        from drivers import solo_challenge
        return {"ok": solo_challenge.cancel(end_round=True)}

    @app.get("/api/rounds/status")
    def rounds_status():
        from drivers import round_engine
        return {"ok": True, **round_engine.status()}

    @app.post("/api/rounds/end")
    def rounds_end():
        # END ROUND: the leader on raw points wins it; celebration, then the intermission.
        from drivers import round_engine
        if state.show_phase != "live":
            return {"ok": False, "reason": "No show is live."}
        ok = round_engine.end_round("operator")
        return {"ok": ok, "reason": None if ok else "A round is already ending / in intermission."}

    class RoundGoto(BaseModel):
        round: int          # 1-based, as the admin card numbers them

    @app.post("/api/rounds/goto")
    def rounds_goto(body: RoundGoto):
        # GO TO ROUND (2026-11-29, rehearsal): jump the live show to that round.
        from drivers import round_engine
        ok, msg = round_engine.goto_round(int(body.round) - 1)
        return {"ok": ok, "reason": msg or None}

    @app.post("/api/rounds/next")
    def rounds_next():
        # START NEXT ROUND: ends the intermission now.
        if not state.intermission_active:
            return {"ok": False, "reason": "Not in an intermission."}
        if state.night_break:     # between two shows of a night: START NEXT SHOW
            return {"ok": show_engine.next_night_show("operator")}
        from drivers import win_sequence_engine
        win_sequence_engine._end_intermission("operator")
        return {"ok": True}

    @app.post("/api/show/new-game")
    def show_new_game():
        # Admin START NEW GAME: stop the game, blank panels, back to Setup; the music plays on (2026-12-02).
        show_engine.new_game_setup()
        return {"ok": True}

    # ------------------------------------------
    # SHOW DESIGNER (2026-10-17): saved shows = playlists. Desktop page
    # web/static/designer.html; storage drivers/show_library.py.
    # ------------------------------------------
    @app.get("/designer")
    def designer_page():
        return FileResponse(_DESIGNER_HTML_PATH)

    class ShowName(BaseModel):
        name: str

    class ShowRename(BaseModel):
        name: str
        new_name: str

    class ShowSave(BaseModel):
        name: str
        intro: Optional[bool] = None
        outro: Optional[bool] = None
        questions: Optional[bool] = None
        listen: Optional[bool] = None
        practice: Optional[bool] = None
        low: Optional[str] = None
        high: Optional[str] = None
        items: Optional[list[dict]] = None
        rounds: Optional[list[dict]] = None

    class DecadeTag(BaseModel):
        filename: str
        decade: str

    @app.get("/api/shows")
    def shows_list():
        last = show_library.last_played()
        return {"ok": True, "shows": show_library.with_estimates(show_library.all_shows("created")),
                "linger_now": int(state.autoadv_linger_pct),
                "selected": state.show_selected, "last_played": last["name"] if last else "",
                "running": show_runner.running_name(), "decades": show_library.DECADES,
                "wheel_decades": sorted(config.MUSIC_DECADES), "name_max": show_library.NAME_MAX,
                # round list (docs/rounds_design.md): defaults the designer shows for blank fields
                "round_types": list(show_library.ROUND_TYPES), "default_goal": state.game_win_score,
                "round_points_per_song": config.ROUND_POINTS_PER_SONG_ESTIMATE,
                "round_safety_songs": config.ROUND_SAFETY_SONGS,
                "round_price_questions": config.ROUND_PRICE_QUESTIONS_DEFAULT,
                "round_medley_clips": _medley_default_clips(), "est": show_library.preview_estimates()}

    @app.get("/api/shows/get")
    def shows_get(name: str):
        show = show_library.get(name)
        return {"ok": bool(show), "show": show}

    @app.post("/api/shows/new")
    def shows_new():
        return {"ok": True, "show": show_library.create()}

    @app.post("/api/shows/save")
    def shows_save(body: ShowSave):
        fields = {k: v for k, v in body.dict().items() if k != "name" and v is not None}
        show = show_library.update(body.name, fields)
        if show is None:
            return {"ok": False, "reason": "Show not found."}
        return {"ok": True, "show": show, "saved_at": show["updated_at"]}

    @app.post("/api/shows/rename")
    def shows_rename(body: ShowRename):
        err = show_library.rename(body.name, body.new_name)
        return {"ok": err is None, "reason": err, "name": body.new_name.strip() if err is None else body.name}

    @app.post("/api/shows/delete")
    def shows_delete(body: ShowName):
        if show_runner.running_name() == body.name:
            return {"ok": False, "reason": "That show is running right now."}
        ok = show_library.delete(body.name)
        if ok and state.show_selected == body.name:
            state.show_selected = ""
        return {"ok": ok}

    @app.post("/api/shows/duplicate")
    def shows_duplicate(body: ShowName):
        show = show_library.duplicate(body.name)
        return {"ok": bool(show), "show": show}

    @app.post("/api/shows/select")
    def shows_select(body: ShowName):
        if not show_library.get(body.name):
            return {"ok": False, "reason": "Show not found."}
        state.show_selected = body.name
        return {"ok": True}

    @app.post("/api/shows/run")
    def shows_run(body: ShowName):
        if not show_library.get(body.name):
            return {"ok": False, "reason": "Show not found."}
        ok = show_engine.start_show(body.name)
        return {"ok": ok, "reason": None if ok else "A show is already running -- stop it first."}

    # Saved nights (2026-12-05): named lists of shows for the Setup page; the
    # panel menu's hands-off start runs the last one loaded (drivers/night_library.py).
    class NightSave(BaseModel):
        name: str
        shows: list[str]

    @app.get("/api/nights")
    def nights_list():
        from drivers import night_library
        return {"ok": True, **night_library.all_nights()}

    @app.post("/api/nights/save")
    def nights_save(body: NightSave):
        from drivers import night_library
        night = night_library.save(body.name, body.shows)
        return {"ok": bool(night), "night": night,
                "reason": None if night else "A night needs a name and at least one show."}

    @app.post("/api/nights/delete")
    def nights_delete(body: ShowName):
        from drivers import night_library
        return {"ok": night_library.delete(body.name)}

    @app.post("/api/nights/load")
    def nights_load(body: ShowName):
        """Marks the night as the last loaded (the auto-start night); name "" = none."""
        from drivers import night_library
        return {"ok": night_library.mark_loaded(body.name)}

    @app.get("/api/shows/songs")
    def shows_songs():
        """Song picker: every library track with its decade (undated ones are
        greyed out on the page until tagged) and planned length, plus what the
        preview player needs. The web Show Designer gets the same list
        (drivers/web_sync.py)."""
        from drivers import web_sync
        return dict(web_sync.catalog(), ok=True)

    @app.get("/api/shows/questions")
    def shows_questions():
        """The preview asks each song's saved questions (the web gets the same)."""
        from drivers import web_sync
        return dict(web_sync.questions(), ok=True)

    @app.get("/designer/sim")
    def designer_sim_page():
        """Show preview: plays a saved show in the browser (music, panels,
        marquee). The web Show Designer serves the same page."""
        return FileResponse(_SIM_HTML_PATH)

    @app.get("/api/shows/bed-audio")
    def shows_bed_audio(name: str):
        """Intro theme / wheel theme / stabs for the preview player."""
        from drivers import web_sync
        path = web_sync.bed_path(name)
        if path is None:
            return JSONResponse({"ok": False, "reason": "not found"}, status_code=404)
        return FileResponse(path)

    @app.post("/api/shows/tag-decade")
    def shows_tag_decade(body: DecadeTag):
        """Quick decade chip on the Show Designer: a decade set by hand counts as verified."""
        if body.decade not in config.MUSIC_DECADES:
            return {"ok": False, "reason": "unknown decade"}
        path = _safe_music_path(body.filename)
        track = next((t for t in music_library.all_tracks() if t["path"] == path), None) if path else None
        if track is None:
            return {"ok": False, "reason": "file not found in library"}
        music_metadata_engine.save_metadata_for(sanitize_track_key(track["title"], track["artist"]),
                                                decade=body.decade)
        track_record.touch_edited(path)
        return {"ok": True, "decade": body.decade}

    @app.post("/api/game/intermission-pause")
    def intermission_pause():
        ok = win_sequence_engine.pause_intermission()
        return {"ok": ok, "reason": None if ok else "No active intermission to pause."}

    @app.post("/api/game/intermission-resume")
    def intermission_resume():
        ok = win_sequence_engine.resume_intermission()
        return {"ok": ok, "reason": None if ok else "Intermission isn't paused."}

    class IntermissionRemainingSet(BaseModel):
        minutes: float

    @app.post("/api/game/intermission-set-remaining")
    def intermission_set_remaining(body: IntermissionRemainingSet):
        # "The crowd's taking too long to get ready" control (2026-08-12):
        # overrides however much time is left, whether the countdown is
        # currently paused or still running -- works in either direction.
        ok = win_sequence_engine.set_intermission_remaining_seconds(body.minutes * 60.0)
        return {
            "ok": ok, "reason": None if ok else "No active intermission.",
            "intermission_remaining_seconds": win_sequence_engine.get_intermission_remaining_seconds(time.time()),
        }

    @app.post("/api/overlay/status-hold")
    def overlay_status_hold(body: OverlayHold):
        # Virtual Gamepad "Status Overlay Hold" -- same panel-3 overlay as a
        # physical Btn1 hold (inputs/gamepad.py::_process_btn1_hold()/
        # _handle_btn1_release()). On release, mirrors the hardware's
        # persistence window instead of dropping the icon instantly.
        state.btn1_hold_overlay_active = body.active
        if not body.active:
            state.btn1_hold_overlay_until = time.time() + config.BTN1_HOLD_OVERLAY_PERSIST_SECONDS
        return {"ok": True}

    @app.post("/api/overlay/token-hold")
    def overlay_token_hold(body: OverlayHold):
        # Virtual Gamepad "Token Counter Overlay" -- mirrors a physical Btn3
        # hold (no persistence window, same as the hardware behavior).
        state.btn3_token_overlay_active = body.active
        return {"ok": True}

    @app.post("/api/system/ai-suppress/toggle")
    def ai_suppress_toggle():
        # Virtual Gamepad "Master AI Suppress Toggle" -- same flag the
        # desktop overlay panel's checkbox flips (graphics/overlay_panel.py).
        state.ai_suppressed = not state.ai_suppressed
        print(f"[WEB REMOTE] Suppress AI Functions -> {state.ai_suppressed}")
        return {"ok": True, "ai_suppressed": state.ai_suppressed}

    @app.post("/api/sfx/toggle")
    def sfx_toggle():
        # Operator page "SOUND EFFECTS" checkbox -- the game sounds ding/
        # buzzer/bigwin/coin/buzz_short (inputs/gamepad.py), honk, siren.
        # Sweepers have their own checkbox since 2026-10-27 (below).
        state.sfx_setting = not state.sfx_setting      # the operator's setting (an intermission holds it off)
        print(f"[WEB REMOTE] Game SFX -> {state.sfx_setting}")
        return {"ok": True, "sfx_enabled": state.sfx_setting}

    @app.post("/api/sweepers/toggle")
    def sweepers_toggle():
        # Operator page "SWEEPERS" checkbox -- song-change and medley whooshes
        # only; the spoken announcements are the ANNOUNCEMENTS checkbox.
        state.sweepers_setting = not state.sweepers_setting   # the operator's setting (an intermission holds it off)
        if not state.sweepers_enabled:
            deck_orchestrator.dj_engine.stop_sweeper()
        print(f"[WEB REMOTE] Sweepers -> {state.sweepers_setting}")
        return {"ok": True, "sweepers_enabled": state.sweepers_setting}

    @app.post("/api/questions/ask")
    def questions_ask():
        # ASK QUESTIONS panic button (drivers/ask_questions.py): lifts
        # suppression, asks now, or jumps to the next song with questions.
        from drivers import ask_questions
        return ask_questions.ask()

    @app.post("/api/space-invaders/toggle")
    def space_invaders_toggle():
        # Virtual Gamepad "Space Invaders Mode Toggle" -- same entry/exit
        # hooks as the physical Btn1+Btn3 combo / Btn7/Btn8 exit. Entry is
        # scoped to DJ mode only, mirroring the hardware combo's own guard.
        if state.mode == state.MODE_SPACE_INVADERS:
            space_invaders_engine.exit_space_invaders()
            return {"ok": True, "active": False}
        if state.mode == state.MODE_DJ:
            space_invaders_engine.enter_space_invaders()
            return {"ok": True, "active": True}
        return {"ok": False, "active": state.mode == state.MODE_SPACE_INVADERS,
                "message": "Can only enter Space Invaders from DJ mode."}

    @app.post("/api/space-invaders/move")
    def space_invaders_move(body: SiMove):
        # Virtual D-pad: sets the web-held direction inputs/gamepad.py's
        # _held_space_invaders_direction() polls every frame, same as a
        # held key/hat/axis. See state.web_si_direction's docstring for the
        # dead-man's-switch expiry reasoning.
        direction = 1 if body.direction > 0 else (-1 if body.direction < 0 else 0)
        state.web_si_direction = direction
        state.web_si_direction_expires_at = (
            time.time() + _WEB_SI_DIRECTION_HOLD_SECONDS if direction != 0 else 0.0
        )
        return {"ok": True}

    @app.post("/api/space-invaders/fire")
    def space_invaders_fire():
        if state.mode == state.MODE_SPACE_INVADERS:
            space_invaders_engine.fire()
        return {"ok": True}

    @app.post("/api/westminster/test")
    def westminster_test():
        # Lazy import: same circular-import reasoning as the quiz/game
        # lazy imports above -- avoid pulling drivers.westminster_engine in
        # at this module's top level.
        from drivers import westminster_engine
        westminster_engine.trigger_test()
        return {"ok": True}

    @app.post("/api/system/shutdown")
    def system_shutdown():
        # Just raises the flag -- the actual graceful-shutdown sequence
        # (cache saves, DMX blackout, driver stop, pygame.quit()) runs on
        # the MAIN thread in main.py's game loop, which polls
        # state.shutdown_requested every frame via inputs.gamepad.
        # process_events(). Doing the teardown here (a uvicorn worker
        # thread) would touch pygame/DMX state from off the main thread.
        print("[WEB REMOTE] SHUTDOWN APP requested via web remote.")
        state.shutdown_reason = "WEB REMOTE"
        state.shutdown_requested = True
        return {"ok": True}

    @app.post("/api/system/poweroff")
    def system_poweroff():
        # Administrator action: powers off the Raspberry Pi itself, not
        # just this app. Runs the exact same graceful app teardown as
        # SHUTDOWN APP above (same flag, same main-thread block in
        # main.py), then -- because poweroff_after_exit is set -- that
        # block also shells out to `sudo shutdown -h now` right before
        # exiting. Requires a one-time passwordless sudoers entry on the
        # Pi for that exact command; see pi_deploy/README.md.
        print("[WEB REMOTE] POWER OFF PI (admin) requested via web remote.")
        state.shutdown_reason = "ADMIN POWEROFF (web remote)"
        state.shutdown_requested = True
        state.poweroff_after_exit = True
        return {"ok": True}

    @app.post("/api/system/reboot")
    def system_reboot():
        # Same shape as poweroff above (`sudo reboot` instead of `shutdown
        # -h now`, its own separate passwordless sudoers entry -- see
        # pi_deploy/README.md), so the Pi comes back up on its own.
        print("[WEB REMOTE] RESTART PI (admin) requested via web remote.")
        state.shutdown_reason = "ADMIN REBOOT (web remote)"
        state.shutdown_requested = True
        state.reboot_after_exit = True
        return {"ok": True}

    @app.post("/api/system/restart-app")
    def system_restart_app():
        # Same graceful teardown/main-thread-flag pattern as SHUTDOWN APP,
        # but main.py's teardown block re-execs itself afterward (see
        # state.restart_app_after_exit's own comment) instead of leaving the
        # process exited -- recovers a stuck/misbehaving app without needing
        # physical/SSH access to the Pi.
        print("[WEB REMOTE] RESTART APP (admin) requested via web remote.")
        state.shutdown_reason = "ADMIN RESTART APP (web remote)"
        state.shutdown_requested = True
        state.restart_app_after_exit = True
        return {"ok": True}

    # Pitch Demo (2026-12-15, drivers/pitch_demo.py): the 30-second camera take, run from /pitch.
    @app.get("/pitch")
    def pitch_page():
        from drivers import sfx_engine
        sfx_engine.stop_startup_sound("Pitch Demo opened")
        return FileResponse(os.path.join(_STATIC_DIR, "pitch.html"))

    @app.get("/api/pitch/status")
    def pitch_status():
        from drivers import pitch_demo
        d = pitch_demo.status()
        d["show_phase"] = state.show_phase
        return d

    @app.post("/api/pitch/start")
    def pitch_start():
        from drivers import pitch_demo
        return pitch_demo.start()

    @app.post("/api/pitch/reset")
    def pitch_reset():
        from drivers import pitch_demo
        return pitch_demo.reset()

    @app.post("/api/pitch/video/{clip_id}")
    def pitch_video(clip_id: str):
        from drivers import pitch_demo
        return pitch_demo.video(clip_id)

    @app.post("/api/pitch/video-start")
    def pitch_video_start():
        from drivers import pitch_demo
        return pitch_demo.video_start()

    @app.post("/api/pitch/video-over")
    def pitch_video_over():
        from drivers import pitch_demo
        return pitch_demo.video_over()

    @app.get("/api/player/video")
    def player_video():
        """Pitch Demo video clip (2026-12-17): phones not joined yet ask this; the clip's question or null."""
        from drivers import pitch_demo
        return {"video": pitch_demo.video_phone(), "server_time": time.time()}

    @app.post("/api/pitch/exit")
    def pitch_exit():
        from drivers import pitch_demo
        return pitch_demo.exit_demo()

    @app.post("/api/system/reconnect-gamepad")
    def reconnect_gamepad():
        # Safe to run directly on this uvicorn worker thread -- unlike
        # shutdown above, this only shells out to bluetoothctl and touches
        # no pygame/DMX state. Once BlueZ reports the reconnect, pygame
        # picks the controller back up on its own (inputs/gamepad.py::
        # init_joysticks(), wired to JOYDEVICEADDED).
        print("[WEB REMOTE] Reconnect Gamepad requested via web remote.")
        result = bluetooth_engine.reconnect_paired_devices()
        return result


def get_remote_url():
    return f"http://{get_lan_ip()}:{config.WEB_REMOTE_PORT}"


def _run_uvicorn():
    uvicorn.run(app, host="0.0.0.0", port=config.WEB_REMOTE_PORT, log_level="warning")


if app is not None and uvicorn is not None:
    threading.Thread(target=_run_uvicorn, daemon=True).start()
    print(f"[WEB REMOTE] Serving at {get_remote_url()}.")
else:
    print("[WEB REMOTE] fastapi/uvicorn not installed -- web remote control disabled.")
