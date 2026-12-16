import json
import os
import threading
import time

import config
from state import state
from drivers import deck_orchestrator
from drivers.deck_orchestrator import get_now_playing as get_rekordbox_track

# ==========================================
# AUTO-DJ (Section 4): TRACK-LENGTH AUTO-ADVANCE + VOICE-OVER TRANSITION
# ==========================================
# Auto-DJ is on by default (state.auto_dj_enabled, seeded from
# config.AUTODJ_ENABLED_BY_DEFAULT). Gamepad Btn4 (inputs/gamepad.py,
# JOYBUTTONDOWN index 3, DJ mode only) toggles it via toggle_auto_dj().
#
# Track length comes from state.now_playing_duration -- the exact length of
# the file drivers/deck_orchestrator.py just loaded, since playback reads
# audio/music/ directly now instead of guessing at what Rekordbox has
# loaded. A missing/implausibly short duration falls back to
# config.AUTODJ_DEFAULT_TRACK_SECONDS.
#
# Radio-DJ style overlapping transition (2026-08-07): config.AUTODJ_PRE_SWITCH_SECONDS
# (15s) before the track ends, deck_orchestrator.trigger_announced_track_move()
# fires -- ONE call that loads the next track and runs the full sweeper -> VO ->
# deck-duck -> deck-swell choreography (audio/dj_engine.py::play_sweeper_and_announcement),
# already timed internally to land the swell back to 100% exactly as the VO
# ends. There's no more separate "fire VO now, fire deck move later" scheduling
# dance -- the old two-phase auto_dj_transition_at handoff existed only because
# the old VO system and the MIDI deck move were two uncoordinated pieces that
# had to be manually synced from here; the new engine coordinates them itself.
# If Auto-Announcement is toggled off (state.auto_announce_enabled, Gamepad
# Btn1), trigger_track_move() (plain crossfade, no VO) fires instead.
#
# update() is polled every frame from inputs/gamepad.py::process_events(),
# alongside the other per-frame engines (price_game_engine, mystery_band_engine).


# ==========================================
# FLX4 USB AUDIO "DEAD AIR" FAILSAFE -- REMOVED
# ==========================================
# Direct hardware sampling (audio/dead_air_sniffer.py, sounddevice + RMS)
# was removed: Rekordbox takes exclusive ASIO control of the Pioneer
# DDJ-FLX4, so any attempt to open the physical/virtual audio interface
# alongside it fails with [PaErrorCode -9985] Device unavailable. Auto-DJ
# now relies strictly on the software track-duration timer + deck
# playback state/metadata below to drive transitions.

# Single-trigger guard (race-condition fix): _start_timer() bumps
# _transition_cycle every time it opens a fresh tracking window for the
# current track. _fire_transition() only acts the first time it's called
# within a given cycle -- whichever signal (timer or FLX4 dead-air) gets
# there first wins, and any other signal that fires in the same window is
# a no-op instead of sending a second "Next Track".
_transition_cycle = 0
_last_fired_cycle = -1


_cue_cache = {"mtime": 0.0, "data": {}}
_cue_overrides = {"mtime": 0.0, "data": {}}
_cue_analyzing = set()
_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_json_cached(holder, name):
    path = os.path.join(_BASE, name)
    try:
        mtime = os.path.getmtime(path)
        if mtime != holder["mtime"]:
            with open(path, "r", encoding="utf-8") as f:
                holder["data"] = json.load(f)
            holder["mtime"] = mtime
    except Exception:
        pass
    return holder["data"]


def _cue_for(path, duration):
    """Cue-out seconds for `path` (override > analysis cache), or None."""
    if not config.TRACK_CUES_ENABLED or not path:
        return None
    name = os.path.basename(path)
    over = _load_json_cached(_cue_overrides, config.TRACK_CUE_OVERRIDES_FILE).get(name)
    if isinstance(over, (int, float)) and 0 < over <= duration:
        return float(over)
    hit = _load_json_cached(_cue_cache, config.TRACK_CUES_FILE).get(name)
    if hit and "cue" in hit and hit["cue"] >= duration * 0.3:
        return min(float(hit["cue"]), duration)
    return None


def planned_length(path, duration):
    """Roughly how long a song plays before Auto-DJ moves on (its cue-out
    minus the pre-switch lead) -- the Show Designer's running time."""
    if not duration:
        return 0.0
    cue = _cue_for(path, float(duration)) or float(duration)
    return max(0.0, cue - config.AUTODJ_PRE_SWITCH_SECONDS)


def _analyze_in_background(path, track_key, duration):
    """Track missing from the cue cache (a late addition): analyze it off the
    main thread and, if it's still the playing track, tighten the timer."""
    name = os.path.basename(path)
    if name in _cue_analyzing:
        return
    _cue_analyzing.add(name)

    def work():
        try:
            from drivers import track_cue_engine
            res = track_cue_engine.analyze(path)
            res["sig"] = track_cue_engine._sig(path)
            cache_path = os.path.join(_BASE, config.TRACK_CUES_FILE)
            cache = track_cue_engine.load_cache(cache_path)
            cache[name] = res
            track_cue_engine.save_cache(cache_path, cache)
            cue = _cue_for(path, duration)
            if cue and state.auto_dj_track_key == track_key:
                state.auto_dj_track_duration = cue
                print(f"[AUTO-DJ] Analyzed {name!r}: {res['kind']} ending, cue-out {cue:.0f}s "
                      f"of {duration:.0f}s.")
        except Exception as e:
            print(f"[AUTO-DJ] Cue analysis failed for {name!r}: {e}")
        finally:
            _cue_analyzing.discard(name)

    threading.Thread(target=work, daemon=True, name="track-cue-analysis").start()


def _lookup_duration(title):
    # state.now_playing_duration is the exact length of the track deck_orchestrator
    # just loaded -- no fuzzy title lookup needed now that we read the file
    # directly instead of guessing from a rekordbox.xml match (2026-08-07).
    duration = state.now_playing_duration
    if duration and duration >= config.AUTODJ_MIN_PLAUSIBLE_DURATION_SECONDS:
        # Content-based cue-out (2026-09-29): start the transition where the
        # ending analysis says, not at the full file length.
        cue = _cue_for(state.now_playing_path, float(duration))
        if cue:
            return cue
        return float(duration)
    return config.AUTODJ_DEFAULT_TRACK_SECONDS


def _start_timer(track_key, title, keep_quiz=False):
    global _transition_cycle
    _transition_cycle += 1  # single-trigger guard: opens a fresh transition window
    state.auto_dj_track_key = track_key
    state.auto_dj_track_started_at = time.time()
    if state.now_playing_start_offset:   # started part-way in (Cliffhanger chorus start): keep the cue-out right
        state.auto_dj_track_started_at = state.now_playing_started_at
    state.auto_dj_track_duration = _lookup_duration(title)
    state.auto_dj_announcement_played = False
    state.auto_dj_transition_at = 0.0
    # The new song's first question (Mystery Band) can be served a frame
    # before this runs; keep the count if it already belongs to this track
    # (2026-10-26: a mystery-only song otherwise never advanced after quiz).
    if not (keep_quiz and state.autoadv_track_key == track_key):
        state.autoadv_questions_asked = 0
        state.autoadv_need_leaderboard = False
        state.autoadv_leaderboard_reviewed = False
        state.autoadv_track_key = ""
    state.autoadv_done_at = 0.0
    dur = state.now_playing_duration
    if (config.TRACK_CUES_ENABLED and state.now_playing_path and dur
            and dur >= config.AUTODJ_MIN_PLAUSIBLE_DURATION_SECONDS
            and _cue_for(state.now_playing_path, float(dur)) is None):
        _analyze_in_background(state.now_playing_path, track_key, float(dur))
    print(f"[AUTO-DJ] Tracking {title!r} -- duration {state.auto_dj_track_duration:.0f}s "
          f"(cue-out; transition sequence arms at -{config.AUTODJ_PRE_SWITCH_SECONDS:.0f}s).")


def audition_ending():
    """Jump the playing track to config.WEB_AUTODJ_AUDITION_LEAD_SECONDS
    before its transition point (the content-based cue-out) so an ending can
    be judged by ear without sitting through the song. Seeks the real audio
    and re-aligns Auto-DJ's timer. Shared by the web remote's AUDITION
    ENDING button and the physical yellow arcade button. Returns a dict."""
    if deck_orchestrator.has_pending_move():
        return {"ok": False, "error": "a transition is already in progress"}
    target = max(0.0, state.auto_dj_track_duration
                 - config.AUTODJ_PRE_SWITCH_SECONDS
                 - config.WEB_AUTODJ_AUDITION_LEAD_SECONDS)
    deck_name = "deck1" if state.active_deck == 1 else "deck2"
    if not deck_orchestrator.dj_engine.seek_deck(deck_name, target):
        return {"ok": False, "error": "could not seek the playing track"}
    state.auto_dj_track_started_at = time.time() - target
    state.now_playing_started_at = time.time() - target
    print(f"[AUTO-DJ] Audition: jumped to {target:.0f}s (cue-out at {state.auto_dj_track_duration:.0f}s).")
    return {"ok": True, "seek_to_seconds": round(target, 1)}


def toggle_auto_dj():
    """Web remote's Auto-DJ toggle (web/remote_server.py -- the only trigger
    since 2026-08-12, when the physical Btn4 binding was removed for being
    too easy to bump by accident): flips Auto-DJ on/off and arms the
    panel-3 "a ON"/"a OFF" confirmation overlay (rendered in
    graphics/matrix_canvas.py) for config.AUTODJ_TOGGLE_OVERLAY_SECONDS."""
    state.auto_dj_enabled = not state.auto_dj_enabled
    label = "a ON" if state.auto_dj_enabled else "a OFF"
    state.auto_dj_overlay_text = label
    state.auto_dj_overlay_until = time.time() + config.AUTODJ_TOGGLE_OVERLAY_SECONDS
    print(f"[AUTO-DJ] Toggle -> {label}")


def toggle_auto_announce():
    """Gamepad Btn1, DJ mode only: flips the Auto-Announcement station
    voice-over feature on/off and arms the panel-3 "v ON"/"v OFF"
    confirmation overlay for config.AUTO_ANNOUNCE_TOGGLE_OVERLAY_SECONDS.
    When off, Auto-DJ still auto-advances tracks at the same
    AUTODJ_PRE_SWITCH_SECONDS mark, it just skips the announcement and fires
    a plain crossfade instead.

    Instant Mute (Section 4): switching OFF instantly kills whatever
    sweeper/announcement is currently playing rather than letting it run
    out (dj_engine.stop_announcement()). No volume-reset step needed on the
    way back ON any more -- play_sweeper_and_announcement() and
    preview_announcement() both explicitly set their channels to full volume
    every time they play, so there's no stale-ducked-volume state that could
    carry over from a prior mute (the old cached-Sound-object volume model
    this replaced didn't have that guarantee, which is why it needed an
    explicit reset step)."""
    state.auto_announce_setting = not state.auto_announce_setting   # the operator's setting (an intermission holds it off)
    label = "v ON" if state.auto_announce_setting else "v OFF"
    state.auto_announce_overlay_text = label
    state.auto_announce_overlay_until = time.time() + config.AUTO_ANNOUNCE_TOGGLE_OVERLAY_SECONDS

    if not state.auto_announce_enabled:
        deck_orchestrator.dj_engine.stop_announcement()

    print(f"[AUTO-DJ] Btn1 toggle -> Auto-Announcement {label}")


def notify_manual_track_move():
    """Called by inputs/gamepad.py whenever a manual Next/Prev is triggered
    (gamepad button, joystick axis, or keyboard shim): resets the
    auto-advance timer so Auto-DJ doesn't also fire a transition right on
    top of the manual one. The real per-track duration is re-armed on its
    own the moment the new track is confidently identified (see update()
    below), this just buys that identification window some slack.

    No longer also fires a VO preview here (removed 2026-08-07) -- a manual
    joystick move is now just a clean crossfade, nothing extra layered on
    top. The preview is reachable on demand from the web remote instead
    (web/remote_server.py's /api/announcement/preview,
    drivers/deck_orchestrator.py::preview_announcement()), not tied to
    every real track switch."""
    state.auto_dj_track_started_at = time.time()
    print("[AUTO-DJ] Manual track move -- auto-advance timer reset.")


def _cancel_simon():
    """Advancing to the next song ends any running Simon game -- except a Tipsy Simon ROUND
    (drivers/simon_round.py), whose playlist songs play on under the game (2026-12-14)."""
    from drivers import simon_round
    if simon_round.live():
        return
    if state.mode == state.MODE_SIMON:
        from drivers import simon_engine
        simon_engine.exit_simon()


def _fire_transition(track_key):
    """Plain crossfade, no VO (Auto-Announcement OFF, or the manual/no-VO
    path). Re-arms the timer immediately so this doesn't fire again every
    frame while the crossfade plays out.

    Single-trigger guard: refuses to act twice within the same
    _transition_cycle (see the module-level comment above)."""
    global _last_fired_cycle
    if _last_fired_cycle == _transition_cycle:
        print("[AUTO-DJ] Transition already fired for this track cycle -- ignoring duplicate trigger.")
        return
    _last_fired_cycle = _transition_cycle

    _cancel_simon()
    deck_orchestrator.trigger_track_move("next")
    title, _artist = get_rekordbox_track()
    _start_timer(track_key, title)


def _fire_quiet_transition(track_key):
    """A "Wait, how much?" round's song change: plain crossfade, no sweeper / VO / spin."""
    global _last_fired_cycle
    if _last_fired_cycle == _transition_cycle:
        return
    _last_fired_cycle = _transition_cycle
    print("[AUTO-DJ] Song ended during the price round -- quiet crossfade to the next one.")
    from drivers import show_runner
    show_runner.note_ending("full")
    deck_orchestrator.trigger_quiet_move()
    title, _artist = get_rekordbox_track()
    _start_timer(track_key, title)


def _fire_announced_transition(track_key):
    """Sweeper -> VO -> deck-duck -> deck-swell transition -- one call now
    does what used to take two coordinated phases (see module docstring)."""
    global _last_fired_cycle
    if _last_fired_cycle == _transition_cycle:
        print("[AUTO-DJ] Transition already fired for this track cycle -- ignoring duplicate trigger.")
        return
    _last_fired_cycle = _transition_cycle

    state.auto_dj_announcement_played = True
    _cancel_simon()
    deck_orchestrator.trigger_announced_track_move()
    title, _artist = get_rekordbox_track()
    _start_timer(track_key, title)


def advance_now():
    """Move to the next song right away, the way Auto-DJ would (announced when
    announcements are on). Used by drivers/show_runner.py for a saved show's
    "cut at mm:ss" song endings."""
    track_key = state.factoid_track_key
    if not track_key:
        _cancel_simon()
        deck_orchestrator.trigger_track_move("next")
        return
    if track_key != state.auto_dj_track_key:
        title, _artist = get_rekordbox_track()
        _start_timer(track_key, title)  # opens a fresh single-trigger window
    if state.auto_announce_enabled:
        _fire_announced_transition(track_key)
    else:
        _fire_transition(track_key)


def quiz_advance_enabled():
    """Should this song move on once its quiz is done? A saved-show song set
    to "quiz" always does and one set to "cut" never does (it has its own cut
    point). Everything else, including show songs left at the default "full",
    follows the remote's Auto-advance checkbox (2026-10-26: "full" used to
    override the checkbox, so it silently did nothing during saved shows)."""
    rule = state.show_song_ending
    if rule == "quiz":
        return True
    if rule == "cut":
        return False
    return state.auto_advance_after_quiz


def _load_linger():
    try:
        with open(config.AUTO_ADVANCE_LINGER_PATH, encoding="utf-8") as f:
            state.autoadv_linger_pct = max(0, min(100, int(json.load(f).get("pct", 0))))
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"[AUTO-DJ] Couldn't read linger setting: {e}")


def set_linger(pct):
    """Remote slider: 0 = advance as soon as the quiz is done, 100 = at the
    song's normal end. Saved so it survives a restart."""
    state.autoadv_linger_pct = max(0, min(100, int(pct)))
    try:
        tmp = config.AUTO_ADVANCE_LINGER_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"pct": state.autoadv_linger_pct}, f)
        os.replace(tmp, config.AUTO_ADVANCE_LINGER_PATH)
    except Exception as e:
        print(f"[AUTO-DJ] Couldn't save linger setting: {e}")
    print(f"[AUTO-DJ] Auto-advance linger -> {state.autoadv_linger_pct}%")
    return state.autoadv_linger_pct


_load_linger()


def _quiz_done_advance_due():
    """True once the track's questions are all asked, the last round is over,
    and the leaderboard has fully played (see quiz_advance_enabled)."""
    # 2026-11-18: a round win on the song's last question started this early
    # advance while the win sequence (duck, applause, restore) was still
    # playing; the next song's question then froze until the sequence ended and
    # the intermission began. No quiz-done advance during the win sequence or
    # the intermission that follows it.
    if state.win_sequence_active or state.intermission_active:
        return False
    if not quiz_advance_enabled() or not state.autoadv_leaderboard_reviewed:
        return False
    if state.autoadv_questions_asked <= 0 or state.autoadv_need_leaderboard:
        return False
    if state.mode not in (state.MODE_DJ, state.MODE_SIMON):
        return False  # a question round (or other game) is still running
    # 2026-11-14: the "Who is this?" teaser counts as the song's first question
    # (and with nobody ranked, the leaderboard is "reviewed" at once), while
    # the board is still in DJ mode -- so the song used to be skipped seconds
    # after the teaser armed (Whole Lotta Love, 324s). A live round isn't done.
    from drivers import live_round_engine, mystery_band_engine
    if (state.mystery_active or mystery_band_engine._pending_mystery is not None
            or live_round_engine.is_round_active()):
        return False
    from drivers import factoid_engine
    return not factoid_engine.has_next_queued_question()


def _setup_music(now):
    """START NEW GAME (2026-12-02): music plays on while the next show is set up -- each song runs to
    its cue-out, then a plain crossfade into the next. No announcements, questions or light changes."""
    track_key = state.factoid_track_key
    if not track_key:
        return
    if track_key != state.auto_dj_track_key:
        title, _artist = get_rekordbox_track()
        _start_timer(track_key, title)
        return
    if deck_orchestrator.has_pending_move():
        return
    if now - state.auto_dj_track_started_at < max(0.0, state.auto_dj_track_duration - config.AUTODJ_PRE_SWITCH_SECONDS):
        return
    global _last_fired_cycle
    if _last_fired_cycle == _transition_cycle:
        return
    _last_fired_cycle = _transition_cycle
    print("[AUTO-DJ] Setup music: song over -- plain crossfade to the next one.")
    deck_orchestrator.trigger_plain_move()


def update(now):
    if state.show_phase in ("setup", "countdown"):
        if state.show_phase == "setup" and state.setup_music:
            _setup_music(now)
        return  # no show running (2026-11-26): the decks stay clear -- no timers, no song changes
    if state.medley_active:
        return  # Dance Medley owns transitions until it hands back (drivers/medley_engine.py)
    from drivers import round_engine
    if round_engine.holds_song():
        return  # Cliffhanger: the song stays until the host moves on
    track_key = state.factoid_track_key  # "" until a track is confidently identified
    if not track_key:
        return

    if track_key != state.auto_dj_track_key:
        title, _artist = get_rekordbox_track()
        _start_timer(track_key, title, keep_quiz=True)
        return

    # Auto-DJ keeps running (timers, announcements, transitions) regardless
    # of state.mode -- Quiz Mode gameplay must never suspend it, so the only
    # gate left here is the on/off toggle itself.
    if not state.auto_dj_enabled:
        return
    if deck_orchestrator.has_pending_move():
        return  # a crossfade (manual or auto) is already in flight
    if state.show_song_ending == "cut":
        return  # the saved show ends this song itself (drivers/show_runner.py)

    from drivers import show_runner
    elapsed = now - state.auto_dj_track_started_at
    trigger_at = max(0.0, state.auto_dj_track_duration - config.AUTODJ_PRE_SWITCH_SECONDS)
    if round_engine.price_round_live():
        # "Wait, how much?" round: the playlist plays on under the questions; a song changes only
        # when it ends, with a plain crossfade (no sweeper / announcement / wheel spin).
        if elapsed < trigger_at:
            return
        _fire_quiet_transition(track_key)
        return
    if elapsed < trigger_at:
        if not _quiz_done_advance_due():
            state.autoadv_done_at = 0.0   # (another question was asked: start over)
            return
        # Linger slider: wait a share of the time left in the song. At 100%
        # this never fires early, so the song plays out to its normal end.
        if not state.autoadv_done_at:
            state.autoadv_done_at = now
            if state.autoadv_linger_pct > 0:
                left = trigger_at - elapsed
                print(f"[AUTO-DJ] Quiz done -- lingering {state.autoadv_linger_pct}% "
                      f"of the {left:.0f}s left ({left * state.autoadv_linger_pct / 100:.0f}s).")
        done_elapsed = state.autoadv_done_at - state.auto_dj_track_started_at
        linger = max(0.0, trigger_at - done_elapsed) * state.autoadv_linger_pct / 100.0
        if now < state.autoadv_done_at + linger:
            return
        print("[AUTO-DJ] All questions in and leaderboard reviewed -- advancing early.")
        show_runner.note_ending("quiz")
    else:
        show_runner.note_ending("full")

    if not state.auto_announce_enabled or state.show_background:
        print(f"[AUTO-DJ] {state.auto_dj_track_duration:.0f}s track duration reached -- "
              f"auto-advancing (plain crossfade).")
        _fire_transition(track_key)
        return

    print(f"[AUTO-DJ] {state.auto_dj_track_duration:.0f}s track duration reached -- "
          f"firing announced transition.")
    _fire_announced_transition(track_key)
