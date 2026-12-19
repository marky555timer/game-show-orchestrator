"""drivers/show_engine.py
Trivia Night show flow. Phases (state.show_phase):

  setup     -- the boot menu on the LED panels (drivers/panel_menu.py): network
               page, Load Show, the designer pages. Replaced the old Setup
               screen + AUTO countdown + jukebox auto-start (2026-10-17).
  countdown -- a web-scheduled "Start Game at 7PM".
  dark      -- BLACK: a saved show is loaded and waiting. Any panel button (or
               the joystick / the remote) starts it; a hands-off boot starts it
               by itself.
  intro     -- introTheme.wav + the LED/marquee choreography. With an operator
               there the theme loops ducked under the host until a button
               press; a hands-off boot moves on after ~10s. Then: the wheel
               (if the playlist opens with a spin) -> its decade stab, or
               LetsPlayStab -> the first song, 1s before the stab ends.
  live      -- the show (drivers/show_runner.py plays/records the saved show).
               A spin item mid-show fades the song out, spins the wheel, plays
               the decade stab and dovetails into the next song.
  outro     -- ShowEnd.mp3 + champion banner; afterwards the rig plays
               easy-listening background music (live, show_background) with
               every light dark until a Simon button returns to the panel menu.

Rendering lives in graphics/matrix_canvas.py (+ graphics/menu_pages.py),
drivers/lighting_engine.py, drivers/wled_engine.py and drivers/accent_engine.py,
all reading state. update(now) is pumped from inputs/gamepad.py::process_events().
"""
import os
import random
import time

import config
from state import state
from drivers import midi_driver, deck_orchestrator, show_runner, show_library, show_bed
from audio.audio_engine import play_processed_sound, pick_random_applause, show_end_sound

# ShowEnd.mp3's channel during the outro -- update() keeps its volume in step
# with state.music_volume (play_processed_sound only sets it once).
_show_music_channel = None
_outro_music_started = False

# The running open/spin sequence: {"context": "intro"|"spin", "stage": ...,
# "at": when the next stage starts, "decade": wheel target or "", "path": song}.
_seq = None
_intro_moved_on = False


def mark_operator_interaction():
    """Any physical control (joystick, keyboard) was used: the boot is no
    longer hands-off (drivers/panel_menu.py)."""
    from drivers import panel_menu
    panel_menu.mark_touched("joystick")


# ------------------------------------------------------------- starting
def _prepare(show):
    """Loads `show`'s settings and hands it to the runner."""
    show_library.apply_settings(show)
    from drivers import round_engine
    round_engine.reset_for_show(show)
    state.show_selected = show["name"]
    state.questions_suppressed = not show.get("questions", False)
    state.listen_enabled = bool(show.get("listen", False))  # phone "Listen to the show" checkbox
    state.show_outro_enabled = bool(show.get("outro", True))
    show_runner.begin(show)


def resolve_show(name=None):
    """The named show, else the selected one, else the last played one, else a
    new one from the designer defaults (so there is always something to run)."""
    for candidate in (name, state.show_selected):
        if candidate:
            show = show_library.get(candidate)
            if show:
                return show
    return show_library.last_played() or show_library.create()


def start_show(name=None, hands_off=False, night=None, _night_next=False):
    """Panel menu / web: load a saved show and go to BLACK (dark). A hands-off
    start goes straight on into the intro.
    night: the Setup page's list of shows to play in a row (2026-12-03) -- `name` is its first.
    Any other start is a single show and forgets a night. _night_next: next_night_show()."""
    if state.show_phase not in ("setup", "countdown", "outro", "live"):
        return False
    if state.show_phase == "live" and not state.show_background and not _night_next:
        return False
    from drivers import failover_engine
    if not failover_engine.start_allowed():
        print("[SHOW] Start refused -- the other Pi is running the show (TAKE CONTROL on this Pi's remote).")
        return False
    _stop_background()
    if night is not None:
        set_night(night)
    elif not _night_next:
        set_night([])
    if not _night_next:
        # RESUME (2026-12-15): a new run -- the old resume save becomes the "previous" one
        state.show_run_id = f"{time.time():.3f}"
    state.show_end_by_host = False
    _prepare(resolve_show(name))
    state.show_hands_off = hands_off
    _enter_dark()
    if hands_off:
        begin_intro()
    return True


def enter_dark():
    """Web Setup page "Start Game" / a scheduled countdown reaching zero."""
    return start_show(night=state.night_shows or None)


# ------------------------------------------------------------- a night
def set_night(names):
    """The night's shows in order (2026-12-03). One show or none = an ordinary single show."""
    names = [n for n in (names or []) if show_library.get(n)]
    state.night_shows = names if len(names) > 1 else []
    state.night_index = 0
    state.night_break = False
    state.night_prev_show = ""
    state.night_started_at = 0.0
    state.night_scores = {}
    if state.night_shows:
        print(f"[SHOW] Night of {len(names)} shows: {' -> '.join(names)}.")


def night_next_name():
    """The show that follows the one running (or the break), "" if this is the night's last."""
    i = state.night_index + 1
    return state.night_shows[i] if state.night_shows and i < len(state.night_shows) else ""


def night_view():
    """For the remote and the phones."""
    if not state.night_shows:
        return None
    return {"shows": list(state.night_shows), "index": state.night_index,
            "break": bool(state.night_break), "next": night_next_name(),
            "prev": state.night_prev_show}


def _show_minutes(name):
    """Planned minutes for a saved show at the remote's linger setting (its stamped estimate)."""
    show = show_library.get(name) or {}
    by = ((show.get("est") or {}).get("by_linger")) or {}
    if not by:
        try:
            from drivers import show_estimate
            return float(show_estimate.minutes(show, state.autoadv_linger_pct))
        except Exception:
            return 50.0
    pts = sorted((float(k), float(v)) for k, v in by.items())
    lg = max(pts[0][0], min(pts[-1][0], float(state.autoadv_linger_pct or 0)))
    for (a, va), (b, vb) in zip(pts, pts[1:]):
        if a <= lg <= b:
            return va + (vb - va) * ((lg - a) / (b - a) if b > a else 0)
    return pts[0][1]


def night_progress(now, show_left_s=None):
    """The remote's whole-night bar (2026-12-04): time spent, time left, when each later show starts.
    `show_left_s` is round_engine's forecast for the show in hand (None = its plan)."""
    if not state.night_shows:
        return None
    from drivers import win_sequence_engine
    names = state.night_shows
    i = state.night_index
    brk = config.NIGHT_BREAK_MINUTES * 60
    if state.night_started_at <= 0 and state.show_phase in ("intro", "live") and i == 0:
        state.night_started_at = now
    elapsed = max(0.0, now - state.night_started_at) if state.night_started_at else 0.0
    from drivers import round_engine
    if i >= len(names) - 1 and not state.night_break and round_engine.show_over():
        # 2026-12-12: the night's last show is over -- a full bar and the time it ended.
        end = state.show_ended_at
        return {"shows": list(names), "index": i, "count": len(names), "in_break": False, "next": "",
                "ended": True, "ended_at": end, "finish_at": end, "left_s": 0, "break_s": brk, "marks_s": [],
                "elapsed_s": round(max(1.0, end - state.night_started_at)) if state.night_started_at else 1}
    if state.night_break:
        cur = win_sequence_engine.get_intermission_remaining_seconds(now)
        starts_from = i + 1                     # the next show hasn't begun yet
    else:
        if show_left_s is None:
            show_left_s = 30.0 if state.show_phase == "outro" else _show_minutes(names[i]) * 60
        cur = float(show_left_s)
        starts_from = i + 1
    marks, total = [], cur
    for j in range(starts_from, len(names)):
        if not (state.night_break and j == starts_from):
            total += brk
        marks.append(total)                     # show j starts here (seconds from now)
        total += _show_minutes(names[j]) * 60
    return {"shows": list(names), "index": i, "count": len(names), "in_break": bool(state.night_break),
            "next": night_next_name(), "elapsed_s": round(elapsed), "left_s": round(total), "break_s": brk,
            "finish_at": now + total, "marks_s": [round(m) for m in marks]}


def _start_night_break(now):
    """A show of the night is over and its champion has had the outro: the intermission page with
    config.NIGHT_BREAK_MINUTES on the clock, music playing, then next_night_show()."""
    global _seq
    _seq = None
    show_bed.stop_all(400)
    state.night_prev_show = state.show_selected
    state.night_break = True
    state.show_spin_active = False
    state.show_wheel_started_at = 0.0
    state.show_background = False
    state.show_phase = "live"
    state.show_phase_started_at = now
    state.questions_suppressed = True
    state.mode = state.MODE_DJ
    state.show_energy_max = 0
    state.show_require_decade = False
    state.show_allowed_decades = []
    # the finished show's final standings for the phones' intermission page
    try:
        from drivers import player_profile
        rows = sorted(((pid, p, s) for pid, s in state.show_cumulative_scores.items()
                       for p in [state.quiz_players.get(pid)] if p and s > 0),
                      key=lambda r: r[2], reverse=True)
        state.last_round_board = [{
            "player_id": pid, "rank": i + 1, "score": s,
            "name": p.get("name") or p.get("initials", "???"),
            "emoji": p.get("emoji") or player_profile.DEFAULT_EMOJI,
            "avatar_color": p.get("avatar_color", state.AVATAR_COLORS[0]),
        } for i, (pid, p, s) in enumerate(rows[:10])]
    except Exception as exc:
        print(f"[SHOW] Night break: couldn't build the final board: {exc}")
        state.last_round_board = []
    for player in state.quiz_players.values():
        player["score"] = 0
    state.game_winner_player_id = ""
    state.intermission_paused = False
    state.intermission_paused_remaining = 0.0
    state.intermission_finishing = False
    state.intermission_active = True
    state.intermission_ends_at = now + config.NIGHT_BREAK_MINUTES * 60.0
    path = _pick_energy()
    if path:
        deck_orchestrator.set_cued_track(path)
    deck_orchestrator.trigger_plain_move()
    midi_driver.tween_channel_faders_to(state.music_volume, 3.0)
    print(f"[SHOW] Night break: {config.NIGHT_BREAK_MINUTES} min, then '{night_next_name()}'.")


def next_night_show(why="countdown"):
    """The break between shows is over (its clock ran out, or the remote's START NEXT SHOW): the next
    show loads -- the break music fades into BLACK -- and its intro starts. Players keep their teams;
    scores start again for the new show."""
    nxt = night_next_name()
    state.night_break = False
    state.intermission_active = False
    state.intermission_finishing = False
    state.intermission_paused = False
    state.intermission_ends_at = 0.0
    state.last_round_board = []
    if not nxt:
        return False
    state.night_index += 1
    state.setup_music = True        # _enter_dark() fades the break music instead of cutting it
    print(f"[SHOW] Night: break over ({why}) -- show {state.night_index + 1} of {len(state.night_shows)}, '{nxt}'.")
    ok = start_show(nxt, hands_off=state.show_hands_off, _night_next=True)
    if ok:
        begin_intro()
    return ok


def _enter_dark():
    """Resets everything that means "fresh night" and holds BLACK until a
    button (begin_intro)."""
    global _show_music_channel, _seq
    if _show_music_channel is not None:
        _show_music_channel.fadeout(config.SHOW_DARK_ENTRY_FADE_MS)
        _show_music_channel = None
    show_bed.stop_all(config.SHOW_DARK_ENTRY_FADE_MS)
    if state.setup_music:
        # Music played on through Setup (START NEW GAME, 2026-12-02): fade it into BLACK, then stop the
        # decks (update()), and forget it -- the new show must not count it as its first song
        state.setup_music = False
        deck_orchestrator.cancel_pending_move()
        midi_driver.tween_channel_faders_to(0, config.SHOW_DARK_ENTRY_FADE_MS / 1000.0)
        _pending_deck_stop[0] = time.time() + config.SHOW_DARK_ENTRY_FADE_MS / 1000.0 + 0.1
        state.factoid_track_key = ""
        state.auto_dj_track_key = ""
        state.deck1_track = ("", "")
        state.deck2_track = ("", "")
        state.now_playing_path = ""
    else:
        deck_orchestrator.dj_engine.stop_decks()
    show_runner.forget_current()    # the stopped song is not the show's first song (2026-12-07)
    _seq = None

    # A previous show's question or mystery round must not carry over: it
    # would grade itself during the intro (its buzzer used to cut the intro
    # theme) and keep asking the old song's questions into the first track.
    from inputs import gamepad
    gamepad.cancel_question()

    _reset_asked_tracking(keep_asked=state.night_index > 0)   # a night: no question twice

    now = time.time()
    state.show_phase = "dark"
    state.show_phase_started_at = now
    state.show_scheduled_start_at = 0.0
    state.show_spin_active = False
    state.show_wheel_started_at = 0.0
    state.show_practice_done = False
    if state.show_practice_started_at or state.show_practice_hold:
        state.show_practice_started_at = 0.0
        state.show_practice_hold = False
        from audio.audio_engine import fade_out_game_music
        fade_out_game_music(600)
    state.trivia_confirm_active = False
    state.game_round_number = 1
    state.show_cumulative_scores = {}
    state.last_round_winner_initials = ""
    state.last_round_number = 0
    state.last_round_board = []
    state.game_winner_player_id = ""
    state.quiz_history = []
    from drivers import results_archive
    state.show_session_id = results_archive.new_session_id()
    from drivers import category_round_engine
    category_round_engine.stop("reset for a new show")
    for player in state.quiz_players.values():
        player["score"] = 0
        player.update(streak=0, best_streak=0, correct=0, asked=0, last_points=0, streak_lost=0)
    print(f"[SHOW] BLACK -- '{state.show_selected}' loaded"
          f"{' (hands-off)' if state.show_hands_off else ', waiting for a button'}.")


def _reset_asked_tracking(keep_asked=False):
    """New show = nobody has heard anything yet. The "already asked" memory
    used to last the whole app session, so a restarted show skipped the
    "Who is this?" teaser (the thing that starts each song's questions) for
    every artist asked about in the earlier run, and the first song kept
    last run's half-used question queue."""
    from drivers import mystery_band_engine, ask_questions
    if keep_asked:
        # The next show of a night (2026-12-03): same room, so nothing asked earlier tonight comes again.
        print(f"[SHOW] Next show of the night -- keeping {len(state.asked_question_texts)} asked question(s).")
    else:
        print(f"[SHOW] New show -- forgetting {len(state.asked_artists)} asked artist(s) and "
              f"{len(state.asked_question_texts)} asked question(s).")
        state.asked_artists.clear()
        state.mystery_asked_songs.clear()
        state.asked_question_texts.clear()
    state.mystery_track_key = ""          # re-evaluate the teaser even on the same song
    mystery_band_engine._pending_mystery = None
    ask_questions._pending = None
    state.factoid_track_key = ""          # first song reloads its full question list
    state.track_question_queue = []
    state.autoadv_questions_asked = 0
    state.autoadv_need_leaderboard = False
    state.autoadv_leaderboard_reviewed = False
    state.autoadv_track_key = ""
    state.autoadv_done_at = 0.0
    state.game_active = False             # fresh per-game question count / era slot


def resume_from(snap, own=False):
    """TAKE CONTROL on the backup Pi, or RESUME (Setup page / panel) on this one.
    2026-12-15 (operator: an accidental key stroke must never cost the host the show): it comes back
      * a live song: on the SAME song at the same second (a graded question is not asked again; one
        that was on screen is asked again with a fresh clock);
      * a game round (Fastest Finger, Cliffhanger, Tipsy Simon, Wait how much?): from the round's start,
        its points so far taken back;
      * the intermission: with the time it had left;
      * a night: at the same show of the night, night totals kept -- and a show of the night that had
        FINISHED resumes on the night's next show.
    own=True: the save is this machine's own. Returns a message for the remote."""
    global _seq
    phase = snap.get("phase", "setup")
    info = snap.get("show") or {}
    name = info.get("name", "")
    night = snap.get("night") or {}
    run_id = snap.get("run_id") or f"{time.time():.3f}"
    if phase in ("setup", "countdown") or not name:
        return "There is no show to resume." if own else "The other Pi wasn't running a show -- this Pi is now in charge."
    finished = bool(snap.get("_ended")) or phase == "outro" or bool(night.get("break"))
    if finished or snap.get("background"):
        return _resume_next_of_night(snap, own, run_id)

    # Make sure we have the show (the web sync may not have brought it yet).
    if info.get("data"):
        try:
            show_library.merge([info["data"]], {})
        except Exception as e:
            print(f"[FAILOVER] Couldn't merge the show copy: {e}")
    show = show_library.get(name) or info.get("data")
    if not show:
        return f"Show '{name}' isn't on this Pi."

    if phase in ("dark", "intro"):
        state.show_phase = "setup"
        start_show(name)
        _restore_night(night, run_id)
        _restore_players(snap)
        if phase == "intro":
            begin_intro()
        return f"{'Resumed' if own else 'Took over'} '{name}' at the {'intro' if phase == 'intro' else 'BLACK hold'}."

    # Live: load the show quietly, restore the room, then the song / round / intermission.
    _stop_background()
    from inputs import gamepad
    gamepad.cancel_question()
    _reset_asked_tracking()
    _prepare(show)
    _restore_night(night, run_id)
    _restore_players(snap)
    from drivers import round_engine
    rounds = snap.get("rounds") or {}
    game_round = (snap.get("round_type") not in (None, "", "trivia")) and not rounds.get("between")
    round_engine.restore(rounds, undo_game_points=game_round)
    path, decade = show_runner.resume_point(info)
    now = time.time()
    state.show_hands_off = False
    state.show_intro_waiting = False
    state.show_scheduled_start_at = 0.0
    state.show_spin_active = False
    state.show_wheel_started_at = 0.0
    state.trivia_confirm_active = False
    state.resume_skip_question_key = ""
    inter = snap.get("intermission") or {}
    between = bool(rounds.get("between"))
    if between and round_engine.rounds_exhausted():
        state.show_phase = "live"
        state.show_phase_started_at = now
        stop_show(natural=True)
        return f"'{name}' had played its last round -- went to the outro."

    # The same song, the same second (not for a game round: it starts over with its own music).
    song = snap.get("song") or {}
    same = _resume_same_song(song) if not game_round else None
    if same:
        path, decade = same
    elif path is None and show_runner.mode() == "play":
        state.show_phase = "live"
        state.show_phase_started_at = now
        stop_show(natural=True)
        return f"'{name}' was on its last song -- went to the outro."

    if between:
        # Mid-intermission (or the round's win celebration): the break carries on with its time left.
        left = float(inter.get("left") or 0) if inter.get("active") else state.intermission_minutes * 60.0
        state.last_round_board = list(inter.get("board") or [])
        state.game_winner_player_id = ""
        state.game_active = False
        state.mode = state.MODE_DJ
        state.intermission_paused = False
        state.intermission_paused_remaining = 0.0
        state.intermission_finishing = False
        state.intermission_active = True
        state.intermission_ends_at = now + max(15.0, left)
        print(f"[SHOW] Resume: intermission, {int(left)}s left.")

    state.show_phase = "intro"      # _start_song() flips it to live as the song lands
    state.show_phase_started_at = now
    _seq = {"context": "resume", "stage": "pre", "at": 0.0, "decade": decade, "path": path}
    if same:
        el = int(song.get("elapsed") or 0)
        where = f"'{song.get('title') or os.path.basename(path)}' at {el // 60}:{el % 60:02d}"
    else:
        where = "next song: " + (info.get("next_title") or (os.path.basename(path) if path else "a new song"))
    if game_round:
        where = f"{state.round_name} from its start (its points undone), " + where
    if between:
        where = "the intermission, " + where
    return f"{'Resumed' if own else 'Took over'} '{name}' -- {where}."


def _resume_same_song(song):
    """(path, "") to bring the saved song back where it was, or None (too near its end / not here)."""
    path = song.get("path") or ""
    if not path or not os.path.exists(path):
        fname = song.get("file") or ""
        cand = os.path.join(config.MUSIC_DIR, fname) if fname else ""
        path = cand if cand and os.path.exists(cand) else ""
    if not path:
        return None
    elapsed = float(song.get("elapsed") or 0)
    dur = float(song.get("duration") or 0)
    if dur and elapsed > dur - config.RESUME_MIN_SECONDS_LEFT:
        return None                 # nearly over: the next song is better
    back = max(0.0, elapsed - config.RESUME_BACKUP_SECONDS)
    show_runner.resume_on_song(path)
    if back > 1.0:
        deck_orchestrator.set_start_offset(path, back)
    key = song.get("key") or ""
    if song.get("quiz_done"):
        state.resume_skip_question_key = key        # its question was played: not again
    elif song.get("open_question"):
        # It was on screen, not graded: asked again from the top, with a fresh clock.
        state.asked_question_texts.discard(song["open_question"])
        state.mystery_asked_songs.discard(key)
    print(f"[SHOW] Resume: '{song.get('title') or os.path.basename(path)}' again from {back:.0f}s"
          f"{' (its question was already played)' if song.get('quiz_done') else ''}.")
    return path, ""


def _restore_night(night, run_id):
    """The night (2026-12-15): its show list, which show this is, the night totals so far."""
    state.show_run_id = run_id
    state.show_end_by_host = False
    shows = [n for n in (night.get("shows") or []) if show_library.get(n)]
    if len(shows) < 2 or len(shows) != len(night.get("shows") or []):
        return
    state.night_shows = shows
    state.night_index = max(0, min(int(night.get("index") or 0), len(shows) - 1))
    state.night_started_at = float(night.get("started_at") or 0) or time.time()
    state.night_prev_show = str(night.get("prev") or "")
    state.night_scores = {k: int(v) for k, v in (night.get("scores") or {}).items()}
    state.night_break = False
    state._night_folded = state.night_index if night.get("folded") else None
    print(f"[SHOW] Resume: night of {len(shows)} shows, on show {state.night_index + 1}.")


def _resume_next_of_night(snap, own, run_id):
    """The saved show had finished (or the night's break was on): the night carries on with its next show."""
    night = snap.get("night") or {}
    shows = night.get("shows") or []
    i = int(night.get("index") or 0)
    if len(shows) < 2 or i + 1 >= len(shows):
        return "The last show was already over." if own else "The other Pi's show was already over -- this Pi is now in charge."
    nxt = shows[i + 1]
    if not show_library.get(nxt):
        return f"The night's next show, '{nxt}', isn't on this Pi."
    state.show_phase = "setup"
    _restore_night(night, run_id)
    if not night.get("folded"):
        for pid, v in (snap.get("cumulative") or {}).items():
            state.night_scores[pid] = state.night_scores.get(pid, 0) + int(v)
    _restore_players(snap)
    for p in state.quiz_players.values():
        p["score"] = 0
    state.night_prev_show = (snap.get("show") or {}).get("name", "")
    state.night_index = i + 1
    state._night_folded = None
    state.setup_music = False
    if not start_show(nxt, _night_next=True):
        return f"Couldn't start '{nxt}'."
    state.show_run_id = run_id
    for pid in list(state.show_cumulative_scores):
        state.show_cumulative_scores[pid] = 0       # a new show of the night: its own scores start at 0
    begin_intro()
    return f"{'Resumed' if own else 'Took over'} the night -- show {i + 2} of {len(shows)}, '{nxt}'."


def _restore_players(snap):
    """Players, scores, round and what's been asked, from the other Pi."""
    players = {}
    for pid, p in (snap.get("players") or {}).items():
        players[pid] = {"initials": p.get("initials", "???"), "selected_index": -1, "locked": False,
                        "score": int(p.get("score", 0) or 0),
                        "name": p.get("name") or p.get("initials", "Team"),
                        "emoji": p.get("emoji") or "🎵",
                        "streak": int(p.get("streak", 0) or 0), "best_streak": int(p.get("best_streak", 0) or 0),
                        "correct": int(p.get("correct", 0) or 0), "asked": int(p.get("asked", 0) or 0),
                        "last_points": 0,
                        "avatar_color": p.get("avatar_color") or state.AVATAR_COLORS[0],
                        "bot": bool(p.get("bot"))}
    state.quiz_players = players
    state.show_cumulative_scores = {k: int(v) for k, v in (snap.get("cumulative") or {}).items()}
    state.game_round_number = int(snap.get("round", 1) or 1)
    state.asked_artists = set(snap.get("asked_artists") or [])
    state.mystery_asked_songs = set(snap.get("mystery_asked_songs") or [])
    state.asked_question_texts = set(snap.get("asked_questions") or [])
    s = snap.get("settings") or {}
    for key in ("questions_suppressed", "listen_enabled", "show_outro_enabled", "auto_advance_after_quiz",
                "auto_dj_enabled", "auto_announce_enabled", "sweepers_enabled", "sfx_enabled"):
        if key in s and hasattr(state, key):
            setattr(state, key, bool(s[key]))
    print(f"[FAILOVER] Restored {len(players)} player(s), round {state.game_round_number}, "
          f"{len(state.asked_question_texts)} asked question(s).")
    if any(p.get("bot") for p in players.values()):
        try:
            from drivers import bot_engine
            bot_engine.revive_later()
        except Exception as exc:
            print(f"[BOTS] Couldn't arrange the bots' return: {exc}")


def begin_intro():
    """BLACK -> the open. Any panel button, the joystick's X-, the remote's
    BEGIN, or a hands-off boot."""
    global _seq, _intro_moved_on
    if state.show_phase != "dark":
        return
    show = show_library.get(state.show_selected) or {}
    now = time.time()
    state.show_phase = "intro"
    state.show_phase_started_at = now
    if state.night_shows and state.night_index == 0 and not state.night_started_at:
        state.night_started_at = now
    state.show_wheel_started_at = 0.0
    state.show_wheel_landed = False
    state.show_wheel_target = ""
    _intro_moved_on = False
    _intro_cues_done.clear()
    _seq = None
    decade, path = show_runner.opening()
    _seq = {"context": "intro", "stage": "hold", "at": 0.0, "decade": decade, "path": path}
    if path:
        deck_orchestrator.set_cued_track(path)   # decode it now so it starts on the beat
    if show.get("intro", True):
        show_bed.start_intro()
        state.show_intro_waiting = True
        print(f"[SHOW] Intro started ({'hands-off' if state.show_hands_off else 'waiting for the host'}"
              f"{', wheel -> ' + decade if decade else ''}).")
    else:
        state.show_intro_waiting = False
        print("[SHOW] No intro -- straight in.")
        _move_on(now, swell=False)


_intro_cues_done = set()


def _intro_cues(now):
    """The how-to-play screens' sounds and lights (2026-12-13, config.SHOW_INTRO_*): four bell dings + mechanical bell strikes a beat
    apart + the green light on "ALL WIN? WE ALL TOAST"; the red strobe and the duck-call honk on "ALL WRONG? ANGRY DUCK!".
    Each fires once, and only on time (a lagging frame up to 1 s late still counts); a press that moved
    the intro on before a cue means it never comes."""
    c = config
    el = now - state.show_phase_started_at
    cues = [(f"bell{k}", c.SHOW_INTRO_TOAST_AT_SECONDS + k * c.SHOW_INTRO_BEAT_SECONDS)
            for k in range(int(c.SHOW_INTRO_BELLS))]
    cues += [("green", c.SHOW_INTRO_TOAST_AT_SECONDS), ("red", c.SHOW_INTRO_ALL_WRONG_AT_SECONDS),
             ("honk", c.SHOW_INTRO_ALL_WRONG_AT_SECONDS + c.SHOW_INTRO_HONK_AFTER_SECONDS)]
    for name, at in cues:
        if name in _intro_cues_done or not (at <= el < at + 1.0):
            continue
        _intro_cues_done.add(name)
        try:
            if name.startswith("bell"):
                if state.sfx_enabled and not state.blackout_active:
                    # 2026-12-18 operator: the ding sample AND the real mechanical bell (relay 1) together
                    from drivers import relay_engine
                    from audio.audio_engine import raw_ding
                    relay_engine.ring(c.USB_RELAY_POINT_CHANNEL, 1)
                    play_processed_sound(raw_ding)
            elif name == "green":
                from drivers import green_light_engine
                green_light_engine.hold_for(c.SHOW_INTRO_ALL_WRONG_AT_SECONDS - at, "show open: we all toast")
            elif name == "red":
                from drivers import strobe_engine
                strobe_engine.flash(c.SHOW_INTRO_GAME_AT_SECONDS - at, "(show open: angry duck)")
            elif name == "honk":
                from drivers import honk_engine
                ok, msg = honk_engine.honk("(show open: angry duck)")
                if not ok:
                    print(f"[SHOW] Intro honk skipped: {msg}")
        except Exception as exc:
            print(f"[SHOW] Intro cue {name} failed: {exc!r}")


def restart_intro(play=True):
    """Remote RESTART INTRO (play=True) / BACK TO BEGIN (2026-12-13, operator): anywhere in the open -- the
    how-to-play, the practice round, its hold, the wheel -- everything it started stops and the show is
    back at BLACK; RESTART INTRO then begins it again from the top."""
    global _seq, _intro_moved_on
    if state.show_phase != "intro":
        return False
    from inputs import gamepad
    from audio.audio_engine import fade_out_game_music, set_game_music_duck
    try:
        gamepad.cancel_question()          # the practice question, if it's up
    except Exception as exc:
        print(f"[SHOW] Restart intro: cancelling the question failed: {exc!r}")
    fade_out_game_music(300)               # Pac-Man Fever
    try:
        set_game_music_duck(1.0)
    except Exception:
        pass
    show_bed.stop_all(fade_ms=300)         # intro theme, wheel theme, stab
    try:
        from drivers import green_light_engine, strobe_engine
        green_light_engine._hold_until = 0.0
        strobe_engine._event_until = 0.0
    except Exception:
        pass
    state.mode = state.MODE_DJ
    state.show_practice_started_at = 0.0
    state.show_practice_hold = False
    state.show_practice_done = False
    state.show_wheel_started_at = 0.0
    state.show_wheel_landed = False
    state.show_spin_active = False
    state.show_intro_waiting = False
    _seq = None
    _intro_moved_on = False
    _intro_cues_done.clear()
    state.show_phase = "dark"
    state.show_phase_started_at = time.time()
    print(f"[SHOW] Intro {'restarted from the top' if play else 'stopped -- back to BLACK'} (remote).")
    if play and not (state.blackout_active or state.show_paused):
        begin_intro()          # (blacked out / paused: it waits at BLACK -- BEGIN when you're back)
    return True


def skip_intro():
    """The host is done talking: a panel button, the joystick's X-, the
    remote's PLAY TRACK. Moves the intro on (once)."""
    if state.show_phase != "intro":
        return
    now = time.time()
    if _seq and _seq.get("stage") == "practice_hold":
        # Practice round over, the host has been talking (2026-12-04): this press brings the wheel / the
        # first song. A press in the first moments is a late practice answer, not the host -- ignored.
        if now - _seq.get("held_at", 0) >= config.PRACTICE_HOLD_IGNORE_SECONDS:
            from audio.audio_engine import fade_out_game_music
            print("[SHOW] Host moved on after the practice round.")
            state.show_practice_hold = False
            fade_out_game_music(config.PRACTICE_MUSIC_FADE_MS)
            _seq["stage"] = "pre"
            _seq["at"] = now + config.PRACTICE_MUSIC_FADE_MS / 1000.0 * 0.5
        return
    if _intro_moved_on:
        return
    _move_on(now, swell=True)


def opening_stage():
    """Where the opening is, for the remote's GO TO THE MUSIC button (2026-11-30):
    "waiting" (theme looping under the host), "theme" (its swell), "wheel", "stab" or ""."""
    if state.show_phase != "intro":
        return ""
    if state.show_intro_waiting:
        return "waiting"
    stage = (_seq or {}).get("stage", "")
    return {"pre": "theme"}.get(stage, stage)       # "practice" while it runs, "practice_hold" after it


def intro_dmx_look(now):
    """The DMX rig during the open (2026-12-14, operator: no rapid flashing): "dark" until the centre
    marquee lights up around TRIVIACADE (config.SHOW_INTRO_TWINKLE_START_SECONDS), then steady "white" held
    through the open, the wheel and the stab. "yellow" for the Pac-Man practice round -- from the moment
    the host presses PLAY PRACTICE ROUND (skip_intro) through the practice hold."""
    stage = (_seq or {}).get("stage", "")
    if stage in ("practice", "practice_hold"):
        return "yellow"
    if _intro_moved_on and stage == "pre" and practice_next():
        return "yellow"
    if stage in ("wheel", "stab") or _seq and _seq.get("practice_done"):
        return "white"
    if now - state.show_phase_started_at >= config.SHOW_INTRO_TWINKLE_START_SECONDS:
        return "white"
    return "dark"


def after_practice_next():
    """What the host's press brings once the practice round is over: "wheel", "song" or ""."""
    if state.show_phase != "intro" or (_seq or {}).get("stage") != "practice_hold":
        return ""
    return "wheel" if _seq.get("decade") else "song"


def _move_on(now, swell):
    """Intro theme swells back up and fades; then the wheel, a stab, or the song."""
    global _intro_moved_on
    _intro_moved_on = True
    state.show_intro_waiting = False
    if now - state.show_phase_started_at >= config.SHOW_INTRO_GOAL_AT_SECONDS:
        # past GOAL: the song plays to its own end, then straight on the moment it goes silent (2026-12-13)
        left = show_bed.finish_intro()
        _seq["stage"] = "pre"
        _seq["at"] = now
        _seq["wait_intro_until"] = now + left + 2.0      # safety: never wait longer than this
        return
    delay = show_bed.release_intro(swell=swell)
    _seq["stage"] = "pre"
    _seq["at"] = now + delay


def start_spin(decade, path):
    """drivers/show_runner.py (via deck_orchestrator): a spin item comes before
    the next song -- fade the song out, then the wheel, the stab, the song."""
    global _seq
    if state.show_spin_active:
        return
    now = time.time()
    state.show_spin_active = True
    state.show_wheel_started_at = 0.0
    state.show_wheel_landed = False
    state.show_wheel_target = decade
    deck_orchestrator.set_cued_track(path)
    midi_driver.tween_channel_faders_to(0, config.SHOW_SPIN_DECK_FADE_SECONDS)
    _seq = {"context": "spin", "stage": "fade_deck", "at": now + config.SHOW_SPIN_DECK_FADE_SECONDS,
            "decade": decade, "path": path}
    if state.mode == state.MODE_SIMON:
        from drivers import simon_engine
        simon_engine.exit_simon()
    print(f"[SHOW] Spin before the next song (lands on {decade}).")


def _start_wheel(now):
    state.show_wheel_target = _seq["decade"]
    state.show_wheel_landed = False
    state.show_wheel_spin_seconds = (max(config.SHOW_WHEEL_MIN_SPIN_SECONDS, show_bed.wheel_theme_seconds())
                                     + config.SHOW_WHEEL_EXTRA_SECONDS)
    state.show_wheel_started_at = now
    show_bed.start_wheel_theme()
    _seq["stage"] = "wheel"
    _seq["at"] = now + state.show_wheel_spin_seconds


def _land_wheel(now):
    show_bed.stop_wheel_theme()
    state.show_wheel_landed = True
    state.show_chosen_decade = _seq["decade"]
    length = show_bed.play_decade_stab(_seq["decade"])
    _seq["stage"] = "stab"
    _seq["at"] = now + max(0.0, length - config.SHOW_STAB_LEAD_SECONDS)
    print(f"[SHOW] Wheel landed on {_seq['decade']}.")


def _update_seq(now):
    global _seq
    if (_seq is not None and _seq["stage"] == "practice_hold"
            and now >= state.show_practice_music_ends_at):       # the practice song has played through once
        print("[SHOW] Practice song over -- moving on.")
        state.show_practice_hold = False
        _seq["stage"] = "pre"
        _seq["at"] = now
    if _seq is None or _seq["stage"] in ("hold", "practice_hold") or now < _seq["at"]:
        return
    if _seq.get("wait_intro_until"):
        if now < _seq["wait_intro_until"] and show_bed.intro_busy():
            return                          # the intro song is still playing out
        _seq["wait_intro_until"] = 0.0
    stage = _seq["stage"]
    if stage == "fade_deck":
        deck_orchestrator.dj_engine.stop_decks()
        _start_wheel(now)
    elif stage == "pre":
        if _seq["context"] == "intro" and not _seq.get("practice_done") and _practice_wanted():
            _start_practice(now)
        elif _seq["decade"]:
            _start_wheel(now)
        elif _seq["context"] == "intro" and (show_library.get(state.show_selected) or {}).get("intro", True):
            length = show_bed.play_lets_play()
            _seq["stage"] = "stab"
            _seq["at"] = now + max(0.0, length - config.SHOW_STAB_LEAD_SECONDS)
        else:
            _start_song(now)
    elif stage == "practice":
        _update_practice(now)
    elif stage == "wheel":
        _land_wheel(now)
    elif stage == "stab":
        _start_song(now)


# ---------------------------------------------------------- practice
def _practice_wanted():
    """The show's "practice" option (default on) -- and only when the show asks questions at all."""
    show = show_library.get(state.show_selected) or {}
    return (bool(show.get("practice", True)) and not state.questions_suppressed
            and state.night_index == 0)      # a night's later shows: the room already knows how


def _wav_seconds(path):
    try:
        import wave
        with wave.open(path) as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        try:
            from audio.audio_engine import pygame
            return pygame.mixer.Sound(path).get_length()
        except Exception:
            return 75.0


def _start_practice(now):
    """Practice round (2026-12-03): the open's lettering slides away, "PRACTICE!" takes the top strip
    (graphics/matrix_canvas.py::_render_practice) and pacManFever.wav plays as game music; the question
    follows at config.PRACTICE_QUESTION_AT_SECONDS."""
    from audio.audio_engine import play_random_game_music
    state.show_practice_started_at = now
    state.show_practice_done = False
    show = show_library.get(state.show_selected) or {}
    state.show_practice_wipe = bool(show.get("intro", True))
    _seq["stage"] = "practice"
    _seq["at"] = 0.0
    _seq["practice_asked"] = False
    if os.path.exists(config.PRACTICE_MUSIC_PATH):
        play_random_game_music(config.PRACTICE_MUSIC_PATH)   # plays through once; its end moves the show on
        state.show_practice_music_ends_at = now + _wav_seconds(config.PRACTICE_MUSIC_PATH)
    else:
        print(f"[SHOW] Practice music missing ({config.PRACTICE_MUSIC_PATH}) -- practice runs silent.")
    print("[SHOW] Practice round: one question, not scored.")


def _update_practice(now):
    from drivers import factoid_engine
    el = now - state.show_practice_started_at
    if not _seq["practice_asked"]:
        if el < config.PRACTICE_QUESTION_AT_SECONDS:
            return
        _seq["practice_asked"] = True
        factoid_engine._apply_active_question(dict(config.PRACTICE_QUESTION), "PRACTICE")
        state.mode = state.MODE_GAME
        return
    # The question runs the normal way (live_round_engine grades it, the board holds the answer, then
    # graphics/matrix_canvas.py returns to DJ mode) -- that return is the cue to move on.
    if state.mode == state.MODE_GAME and el < config.PRACTICE_MAX_SECONDS:
        return
    if state.mode == state.MODE_GAME:
        print("[SHOW] Practice round ran too long -- moving on.")
        state.mode = state.MODE_DJ
        state.factoid_choices = []
        state.factoid_question = ""
        state.round_deadline_at = 0.0
        state.quiz_locked = False
    _end_practice(now)


def _end_practice(now):
    from audio.audio_engine import fade_out_game_music
    state.show_practice_started_at = 0.0
    state.show_practice_done = True
    state.factoid_category = ""
    # Practice answers never count toward idle-team detection or anything else.
    for p in state.quiz_players.values():
        p["last_points"] = 0
    _seq["practice_done"] = True
    from drivers import selftest_engine
    if state.show_hands_off or selftest_engine.active() or config.DEMO_MODE:   # nobody to press a button
        fade_out_game_music(config.PRACTICE_MUSIC_FADE_MS)
        _seq["stage"] = "pre"
        _seq["at"] = now + config.PRACTICE_MUSIC_FADE_MS / 1000.0 * 0.5
        print("[SHOW] Practice round over -- on with the show (hands-off).")
        return
    # 2026-12-04: hold here for the host's announcement until the practice song has played through once
    # (then the show moves on by itself -- unattended shows too); a panel button, the keyboard or the admin
    # page's SPIN THE WHEEL / PLAY FIRST SONG (skip_intro) moves it on sooner. Meanwhile it looks like the
    # end of any trivia question: the board shows the song over the leaderboard / animation cycle.
    state.show_practice_hold = True
    try:
        from drivers import idle_cycle_engine
        idle_cycle_engine._enter_phase("leaderboard" if state.quiz_players else "dancing", now)
    except Exception as exc:
        print(f"[SHOW] Practice hold: idle cycle didn't start: {exc!r}")
    _seq["stage"] = "practice_hold"
    _seq["held_at"] = now
    _seq["at"] = 0.0
    left = max(0.0, state.show_practice_music_ends_at - now)
    print(f"[SHOW] Practice round over -- the song plays out ({left:.0f} s, or any button sooner), then the wheel / first song.")


def practice_active():
    return bool(state.show_practice_started_at)


def _practice_song_up():
    return state.show_phase == "intro" and (_seq or {}).get("stage") in ("practice", "practice_hold")


def set_practice_duck(on):
    """Show Remote's LOWER VOLUME (2026-12-07): the practice song to config.PRACTICE_DUCK_LEVEL while the
    host talks. Only while the practice song is up; the wheel / first song fades it out (and clears it)."""
    from audio.audio_engine import set_game_music_duck, game_music_ducked
    if not _practice_song_up():
        return False
    set_game_music_duck(config.PRACTICE_DUCK_LEVEL if on else 1.0)
    print(f"[SHOW] Practice song {'ducked to ' + str(int(config.PRACTICE_DUCK_LEVEL * 100)) + '%' if on else 'back up'}.")
    return game_music_ducked()


def practice_ducked():
    from audio.audio_engine import game_music_ducked
    return _practice_song_up() and game_music_ducked()


def practice_next():
    """The admin page's intro button (2026-12-03): True while the open will go into the practice round
    next -- the button then reads PLAY PRACTICE ROUND instead of GO TO THE MUSIC."""
    if state.show_phase not in ("dark", "intro") or state.show_practice_started_at:
        return False
    if (_seq or {}).get("practice_done"):
        return False
    return _practice_wanted()


def _start_song(now):
    """The show's next song comes in (dovetailed under the stab's tail)."""
    global _seq
    seq, _seq = _seq, None
    from drivers import round_engine
    if round_engine.whm_waiting():
        # 2026-11-26: the show opens on (or resumes at) a "Wait, how much?" round -- no song now; the
        # round's intro plays over silence and its first song comes in with the first question.
        if state.show_phase == "intro":
            state.show_phase = "live"
            state.show_phase_started_at = now
            print("[SHOW] Intro finished -- live show begins (Wait, how much? round: no song until its first question).")
        show_bed.stop_wheel_theme()
        state.show_spin_active = False
        state.show_wheel_started_at = 0.0
        return
    if seq and seq.get("path"):
        deck_orchestrator.set_cued_track(seq["path"])
    if state.show_phase == "intro":
        state.show_phase = "live"
        state.show_phase_started_at = now
        # Panels stay black until the first song's transition fires, so the
        # previous song's board never flashes up first (2026-10-26).
        state.show_first_song_pending_at = time.time()
        print("[SHOW] Intro finished -- live show begins.")
    midi_driver.tween_channel_faders_to(state.music_volume, config.SHOW_SONG_DOVETAIL_FADE_SECONDS)
    state.board_wipe_fresh = True   # the wheel/intro must not slide out over the new song
    deck_orchestrator.trigger_dovetail_move()
    state.show_spin_active = False
    state.show_wheel_started_at = 0.0


# --------------------------------------------------------- countdown
def schedule_start(target_epoch):
    """'Start Game at 7PM' (web Setup page)."""
    if state.show_phase not in ("setup", "outro") and not state.show_background:
        return False
    state.show_phase = "countdown"
    state.show_phase_started_at = time.time()
    state.show_scheduled_start_at = target_epoch
    return True


def abort_schedule():
    """Countdown page's ABORT button -- back to the panel menu."""
    if state.show_phase != "countdown":
        return False
    state.show_scheduled_start_at = 0.0
    back_to_menu()
    return True


# ------------------------------------------------------------ ending
def accumulate_round_scores():
    """Folds every player's CURRENT per-round score into the night-long
    cumulative tally (win_sequence_engine.start() and stop_show())."""
    for player_id, player in state.quiz_players.items():
        score = player.get("score", 0)
        if score:
            state.show_cumulative_scores[player_id] = (
                state.show_cumulative_scores.get(player_id, 0) + score
            )


def stop_show(natural=False):
    """STOP GAME (web remote), a saved show's last song ending, or a cut on the
    last song -- straight to the outro.
    natural=False (the host stopped it): the resume save keeps the point it was stopped at (2026-12-15)."""
    if state.show_phase != "live" or state.show_background:
        return False
    state.show_end_by_host = not natural
    accumulate_round_scores()

    from inputs import gamepad  # lazy: gamepad imports this module for update()
    gamepad.abort_game_mode_early()

    state.win_sequence_active = False
    state.win_sequence_phase = ""
    state.win_pending_player_id = None
    state.intermission_active = False
    state.intermission_finishing = False
    state.intermission_paused = False
    state.intermission_paused_remaining = 0.0
    state.game_winner_player_id = ""
    for player in state.quiz_players.values():
        player["score"] = 0

    start_outro()
    return True


def start_outro():
    """Fades the deck; ShowEnd.mp3 + applause start SHOW_OUTRO_DECK_FADE_SECONDS
    later (_start_outro_music); then background music (_start_background)."""
    global _show_music_channel, _outro_music_started, _seq
    if state.show_phase == "outro":
        return
    show_runner.note_show_end()
    show_bed.stop_all(400)
    _seq = None
    now = time.time()
    try:
        from drivers import results_archive
        results_archive.snapshot()
    except Exception as exc:   # never let the archive break the outro
        print(f"[RESULTS] snapshot failed: {exc}")
    _end_questions()
    state.show_phase = "outro"
    state.show_phase_started_at = now
    state.show_ended_at = now
    state.show_final_round_number = None
    state.show_spin_active = False
    state.show_song_ending = ""

    _show_music_channel = None
    _outro_music_started = False
    midi_driver.tween_channel_faders_to(0, config.SHOW_OUTRO_DECK_FADE_SECONDS)

    if not state.show_outro_enabled:
        # Outro switched off in the designer: no ShowEnd/applause/banner. Once
        # the deck has faded, update() hands over to the mellow music + blackout.
        _outro_music_started = True
        state.show_outro_message = ""
        state.show_outro_message2 = ""
        _fold_night_scores()
        state.show_outro_music_ends_at = now + config.SHOW_OUTRO_DECK_FADE_SECONDS - 1.0
        print("[SHOW] Outro suppressed -- fading to blackout + mellow music.")
        return
    state.show_outro_message, state.show_outro_message2 = _compute_champion_message()
    state.show_outro_music_ends_at = (
        now + config.SHOW_OUTRO_DECK_FADE_SECONDS + show_end_sound.get_length())
    print(f"[SHOW] Outro started -- {state.show_outro_message!r} {state.show_outro_message2!r}")


def _end_questions():
    """The night is over (2026-11-22): whatever question / teaser / challenge is up goes away and none
    of the song's queued questions follow. The last round ending used to go to the outro with the
    question machinery still armed, so questions carried on over the outro."""
    try:
        from inputs import gamepad
        gamepad.cancel_question()
    except Exception as exc:
        print(f"[SHOW] Outro: cancelling the question failed: {exc}")
    try:
        from drivers import solo_challenge, round_engine
        if solo_challenge.playing():
            solo_challenge.cancel()
        if state.ff_intro_started_at:
            round_engine._end_ff_intro()
    except Exception as exc:
        print(f"[SHOW] Outro: stopping the challenge / intro failed: {exc}")
    state.track_question_queue = []
    state.trivia_confirm_active = False
    state.mode = state.MODE_DJ


def _start_outro_music():
    global _show_music_channel
    deck_orchestrator.dj_engine.stop_decks()
    _show_music_channel = play_processed_sound(show_end_sound)
    play_processed_sound(pick_random_applause())


def _leaders(scores):
    """The initials of the top scorer(s) of {player_id: points}, [] if nobody scored."""
    scores = {pid: v for pid, v in (scores or {}).items() if v and pid in state.quiz_players}
    if not scores:
        return []
    top = max(scores.values())
    return [state.quiz_players[pid].get("initials") or "???" for pid, v in scores.items() if v == top]


def _fold_night_scores():
    """Adds this show's totals to the night's (once per show). Returns the night totals."""
    if not state.night_shows:
        return {}
    key = state.night_index
    if getattr(state, "_night_folded", None) != key:
        state._night_folded = key
        for pid, v in state.show_cumulative_scores.items():
            state.night_scores[pid] = state.night_scores.get(pid, 0) + int(v)
    return state.night_scores


def _compute_champion_message():
    """(stage one, stage two) of the outro banner (2026-12-12, operator): a show inside a night was won
    by someone -- "X WINS THIS GAME!" -- not the whole night. A single show IS the night. The night's
    last show adds a second stage: "...AND THE NIGHT!" when the same team also leads the night, else
    "Y WINS TRIVIA NIGHT!"."""
    night = bool(state.night_shows)
    night_totals = _fold_night_scores()
    game = _leaders(state.show_cumulative_scores)
    last = (not night) or state.night_index >= len(state.night_shows) - 1

    def line(names, what):
        return f"{' & '.join(names)} {'WINS' if len(names) == 1 else 'WIN'} {what}!"
    if not night:
        return (line(game, "TRIVIA NIGHT") if game else "THANKS FOR PLAYING!"), ""
    first = line(game, "THIS GAME") if game else "THANKS FOR PLAYING!"
    if not last:
        return first, ""
    champs = _leaders(night_totals)
    if not champs:
        return first, ""
    if game and set(champs) == set(game):
        return first, "...AND THE NIGHT!"
    return first, line(champs, "TRIVIA NIGHT")


# ------------------------------------------------ after the show
def _pick_energy(low=None, high=None):
    from drivers.music_library import music_library, sanitize_track_key
    from drivers.music_metadata_engine import get_metadata_for
    pool = []
    for t in music_library.all_tracks():
        meta = get_metadata_for(sanitize_track_key(t["title"], t["artist"])) or {}
        rank = meta.get("energy_rank")
        if not rank:
            continue
        if (low is None or rank >= low) and (high is None or rank <= high):
            pool.append(t)
    return random.choice(pool)["path"] if pool else None


def _start_background(now):
    """The outro is over: easy-listening background music, every light dark
    (state.lights_out) until a Simon button returns to the panel menu."""
    global _seq
    _seq = None
    show_bed.stop_all(400)
    state.show_spin_active = False
    state.show_wheel_started_at = 0.0
    state.show_background = True
    state.show_phase = "live"
    state.show_phase_started_at = now
    state.questions_suppressed = True
    state.show_energy_max = config.SHOW_BACKGROUND_ENERGY_MAX
    state.show_require_decade = False
    state.show_allowed_decades = []
    path = _pick_energy(high=config.SHOW_BACKGROUND_ENERGY_MAX)
    if path:
        deck_orchestrator.set_cued_track(path)
    midi_driver.tween_channel_faders_to(
        state.music_volume * config.SHOW_BACKGROUND_VOLUME_PCT / 100.0, 3.0)
    deck_orchestrator.trigger_plain_move()
    print("[SHOW] Background music after the show, lights out (a panel press returns to the menu).")


def _stop_background():
    state.show_background = False
    state.show_energy_max = 0


def start_encore():
    """A panel press during the background music: someone wants to play.
    On-the-fly, energy up, jukebox (blue = TRIVIA QUESTION?); not recorded."""
    if not state.show_background:
        return
    _stop_background()
    state.show_phase_started_at = time.time()
    state.game_round_number = 1
    state.show_cumulative_scores = {}
    path = _pick_energy(low=config.SHOW_ENCORE_ENERGY_MIN)
    if path:
        deck_orchestrator.set_cued_track(path)
    midi_driver.tween_channel_faders_to(state.music_volume, 1.0)
    deck_orchestrator.trigger_announced_track_move()
    print("[SHOW] Encore! Energy up.")


def _clear_decks(keep_music=False):
    """BACK TO SHOW MENU / START NEW GAME / STOP GAME (2026-11-26): stop every bit of music and clear
    the decks. They used to fade to silence but keep going underneath -- the auto-DJ timer still fired
    song changes (transitions, wipes, sweepers) on the silent decks, and a medley ran on.
    keep_music (START NEW GAME, 2026-12-02): the song plays on, so its track details stay; the next
    show's _enter_dark() stops it and clears them."""
    try:
        from drivers import medley_engine
        if medley_engine._run is not None:
            medley_engine._finish(medley_engine._run, "show stopped", handoff=False)
    except Exception as exc:
        print(f"[SHOW] Stop: ending the medley failed: {exc}")
    _end_questions()
    if state.show_practice_started_at or state.show_practice_hold:   # stopped mid-practice: its music goes too
        state.show_practice_started_at = 0.0
        state.show_practice_hold = False
        from audio.audio_engine import fade_out_game_music
        fade_out_game_music(600)
    deck_orchestrator.cancel_pending_move()
    state.win_sequence_active = False
    state.win_sequence_phase = ""
    state.win_pending_player_id = None
    state.intermission_active = False
    state.intermission_finishing = False
    state.intermission_paused = False
    state.intermission_paused_remaining = 0.0
    state.game_winner_player_id = ""
    state.reveal_sweeper_at = 0.0
    state.show_song_ending = ""
    if keep_music:
        return
    state.factoid_track_key = ""         # the auto-DJ has no song to time any more
    state.auto_dj_track_key = ""
    state.deck1_track = ("", "")
    state.deck2_track = ("", "")
    # 2026-11-26: the stopped song's path lingered here, and the next show's playlist tracker
    # (show_runner.begin) took it as "already playing" -- a show whose first song was that same song
    # never counted it, so its playlist stayed on song 1 and that song came round again two songs later.
    state.now_playing_path = ""


def back_to_menu(keep_music=False):
    """Admin remote: full reset -- stop everything and bring the panel menu
    back (Load Show). keep_music: START NEW GAME -- see new_game_setup()."""
    global _seq, _show_music_channel
    show_runner.stop()
    _clear_decks(keep_music)
    show_bed.stop_all(400)
    _seq = None
    if _show_music_channel is not None:
        _show_music_channel.fadeout(600)
        _show_music_channel = None
    from inputs import gamepad
    gamepad.abort_game_mode_early()
    _stop_background()
    state.setup_music = False
    if not keep_music:
        midi_driver.tween_channel_faders_to(0, 0.5)
    state.show_spin_active = False
    state.show_wheel_started_at = 0.0
    state.show_intro_waiting = False
    state.show_phase = "setup"
    state.show_phase_started_at = time.time()
    set_night([])
    from drivers import panel_menu
    panel_menu.reset(touched=True)
    if keep_music:
        return
    _pending_deck_stop[0] = time.time() + 0.6     # a quick fade, then the decks are stopped outright
    print("[SHOW] Back to the panel menu (music stopped, decks cleared).")


def stop_game_now():
    """Remote STOP GAME (2026-11-26): the night's results are saved, then everything stops at once --
    music off, decks cleared -- and it's back to Setup (panels blank). No outro, no background music.
    (A saved show's own ending still goes through stop_show() and its outro.)"""
    if state.show_phase == "setup":
        return False
    try:
        if state.show_phase == "live" and not state.show_background:
            accumulate_round_scores()
        from drivers import results_archive
        results_archive.snapshot()
    except Exception as exc:
        print(f"[SHOW] Stop: saving the results failed: {exc}")
    new_game_setup(keep_music=False)
    print("[SHOW] STOP GAME: stopped now, decks cleared, back to Setup.")
    return True


def new_game_setup(keep_music=True):
    """Admin START NEW GAME / STOP GAME (keep_music=False): the game stops like back_to_menu(), and the panels and HDMI
    board stay BLANK while the operator sets the next game up on the admin page (a physical panel
    button press brings the panel menu back).
    2026-12-02: the music no longer fades -- the room shouldn't go quiet while the next show is picked.
    The song plays on and the auto-DJ crossfades plainly into the next one (state.setup_music) until
    the next show goes to BLACK. If nothing was playing on the decks (the outro, the intro theme, BLACK),
    a background song starts instead."""
    if not keep_music:     # STOP GAME: music off too
        back_to_menu()
        state.setup_blank = True
        print("[SHOW] Stopped, music off, panels blank for setup.")
        return
    was_background = state.show_background
    back_to_menu(keep_music=True)
    state.setup_blank = True
    state.setup_music = True
    deck = deck_orchestrator.dj_engine._channels["deck1" if state.active_deck == 1 else "deck2"]
    audible = deck.get_busy() and midi_driver._current_fader_pct >= 5   # not mid-spin / outro fade
    if audible and not was_background:
        midi_driver.tween_channel_faders_to(state.music_volume, 1.0)   # undo any question duck left behind
    if not audible:
        path = _pick_energy(high=config.SHOW_BACKGROUND_ENERGY_MAX)
        if path:
            deck_orchestrator.set_cued_track(path)
        deck_orchestrator.trigger_plain_move()
        midi_driver.tween_channel_faders_to(
            state.music_volume * config.SHOW_BACKGROUND_VOLUME_PCT / 100.0, 3.0)
        print("[SHOW] New game: stopped, panels blank for setup; background music starting.")
    else:
        print("[SHOW] New game: stopped, panels blank for setup; the music plays on.")


_pending_deck_stop = [0.0]
def _reveal_sweeper(now):
    """A random sweeper at the moment a song-change wipe clears the announcement banner ("GET READY")
    and the new content (the first question) wipes in. drivers/deck_orchestrator.py arms
    state.reveal_sweeper_at for that instant (= the board wipe's hold end)."""
    at = state.reveal_sweeper_at
    if not at or now < at:
        return
    state.reveal_sweeper_at = 0.0
    if not config.SHOW_REVEAL_SWEEPER_ENABLED:
        return              # off (2026-12-02): sweeper + announcement only
    from drivers import cliffhanger_engine, round_engine
    if state.show_background or state.show_phase == "outro":
        return              # the show is over and the lights are out: no sweeper in the dark
    if cliffhanger_engine.active() or round_engine.price_round_live():
        return              # no sweepers during Cliffhanger or a "Wait, how much?" round
    if now - at < 1.5:      # not for a moment we only just caught up to (a stalled frame)
        show_bed.play_random_sweeper()


# ------------------------------------------------------------- frame
def update(now):
    """Per-frame pump, called from inputs/gamepad.py::process_events()."""
    global _outro_music_started, _show_music_channel
    from drivers import panel_menu
    if state.show_phase != "setup":
        state.setup_blank = False
    if state.show_phase == "setup":
        panel_menu.update(now)
    show_runner.update(now)
    from drivers import category_round_engine
    category_round_engine.update(now)
    show_bed.update(now)
    _reveal_sweeper(now)
    from drivers import round_engine, solo_challenge
    solo_challenge.update(now)
    round_engine.update(now)
    from drivers import failover_engine
    failover_engine.update(now)
    from drivers import selftest_engine
    try:
        selftest_engine.update(now)      # Setup page SELF TEST (2026-11-23)
    except Exception as exc:
        print(f"[SELFTEST] update failed: {exc!r}")

    if _pending_deck_stop[0] and now >= _pending_deck_stop[0]:
        _pending_deck_stop[0] = 0.0
        if state.show_phase in ("setup", "dark") or (state.show_phase == "intro" and not _intro_moved_on):
            deck_orchestrator.dj_engine.stop_decks()

    if (state.show_phase == "countdown"
            and state.show_scheduled_start_at
            and now >= state.show_scheduled_start_at):
        start_show()

    if state.show_phase == "intro" and state.show_intro_waiting:
        _intro_cues(now)
        el = now - state.show_phase_started_at
        if state.show_hands_off and el >= config.SHOW_HANDS_OFF_INTRO_SECONDS:
            print("[SHOW] Hands-off: moving the intro on.")
            _move_on(now, swell=False)
        elif el >= config.SHOW_INTRO_AUTO_ADVANCE_SECONDS and not config.DEMO_MODE:
            print("[SHOW] How-to-play done -- the intro song plays out, then the practice round.")
            _move_on(now, swell=False)

    _update_seq(now)

    if (state.show_phase == "outro" and not _outro_music_started
            and now - state.show_phase_started_at >= config.SHOW_OUTRO_DECK_FADE_SECONDS):
        _outro_music_started = True
        _start_outro_music()

    if _show_music_channel is not None:
        if state.show_phase == "outro" and now < state.show_outro_music_ends_at:
            _show_music_channel.set_volume(state.music_volume / 100.0)
        else:
            _show_music_channel = None

    if (state.show_phase == "outro" and _outro_music_started
            and now >= state.show_outro_music_ends_at + 1.0):
        if night_next_name():
            _start_night_break(now)      # a night: the break, then the next show
        else:
            _start_background(now)
