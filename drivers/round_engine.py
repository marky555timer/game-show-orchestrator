"""drivers/round_engine.py
Rounds (2026-11-19, docs/rounds_design.md; step 1 standard trivia, step 3 "Wait, how much?" + Fastest Finger).

Non-trivia rounds (no goal; the leader on points when the round is over wins it):
  * wait_how_much  -- one Price Game question (local bank) per song, `songs` = question count;
  * fastest_finger -- one Dance Medley with its TRUE/FALSE game, `songs` = clip count. No medley
    possible (too few mixable songs) = the round is played as standard trivia instead.
The normal per-song questions are off in both (song_questions_on()).

A night is an ordered list of rounds. A show may carry one:

  show["rounds"] = [{"type": "trivia", "name": "Round 1", "goal": 1500, "songs": 14}, ...]

Every field is optional; a show with no list runs endless standard-trivia rounds, exactly as before
(goal = the show's win score, repeating until STOP GAME). Only "trivia" exists so far -- any other type
is logged and run as trivia until its own build step lands.

Scores: a player's `score` is the ROUND score (zeroed when a round ends), and
state.show_cumulative_scores + `score` is the NIGHT score (every round counts).

A trivia round ends when
  * someone reaches the goal (inputs/gamepad.py -> win_sequence_engine.start), or
  * its songs run out: after `songs` songs have played, the limit-th song's last seconds end the
    round and the leader on raw round points is the winner (update() below), or
  * the operator ends it (END ROUND on the admin page).
Then the existing win celebration -> intermission -> next round runs. begin_round() is called at show
start and whenever an intermission ends.

Songs are counted off state.transition_count (one per song change). The limit defaults to the songs
needed to reach the goal at config.ROUND_POINTS_PER_SONG_ESTIMATE plus config.ROUND_SAFETY_SONGS spare.
"""
import math
import time

import config
from state import state

SUPPORTED_TYPES = ("trivia", "wait_how_much", "fastest_finger", "solo_challenge", "simon", "cliffhanger")
# Solo rounds (2026-11-22): "simon" and "cliffhanger" are a solo_challenge round with its game fixed
# (state.round_solo_game); "solo_challenge" (older shows) lets the host pick. A Cliffhanger round goes
# straight into its pregame (drivers/cliffhanger_engine.py::pregame_*).
SOLO_GAMES = {"simon": "simon", "cliffhanger": "cliffhanger", "solo_challenge": ""}
UNITS = {"trivia": "song", "wait_how_much": "question", "fastest_finger": "clip", "solo_challenge": "challenge"}

# Internals of the running non-trivia round (reset by begin_round).
_sp = {}


def _reset_special():
    _sp.clear()
    _sp.update({"began_at": time.time(), "asked_tc": None, "asking": False, "saw_game": False,
                "asked_at": 0.0, "fails": 0, "medley": False, "retry_at": 0.0, "next_at": 0.0,
                "intro_skip": False, "intro_done": False, "music_back": False})
    if state.ff_intro_started_at:
        _end_ff_intro()
    state.round_special_count = 0


def goal_counts():
    """Reaching the goal ends a standard trivia round and a "Wait, how much?" round (which also ends
    after its question count); Fastest Finger runs to its clip count and goes to the leader on points."""
    return state.round_type in ("trivia", "wait_how_much")


def first_bonus_on(category):
    """The first right answer earns config.FIRST_CORRECT_BONUS_POINTS: the "Who is this?" question,
    and every question of a "Wait, how much?" round (speed points already reward the fastest)."""
    return category == "identify_band" or (category == "price_game" and state.round_type == "wait_how_much")


def holds_song():
    """Keep the song where it is (drivers/auto_dj_engine.py::update): Cliffhanger. A "Wait, how
    much?" round no longer holds it (2026-11-20): the playlist plays on under the questions, songs
    change only when they end, with a plain crossfade (no sweeper / announcement / wheel spin)."""
    from drivers import solo_challenge
    if whm_waiting():
        return True   # "Wait, how much?" before its first question: no song loads (see below)
    if ff_waiting():
        return True   # Fastest Finger before its intro: no song change under the jingle (see below)
    return solo_challenge.holds_song()


def ff_waiting():
    """2026-11-29 (operator): a Fastest Finger round, from its start (usually the end of an intermission)
    until its medley is planned and the intro jingle starts. A song change in those seconds (a song
    reaching its end) started a new song just before the intro cut it off."""
    return (state.round_type == "fastest_finger" and state.show_phase == "live"
            and not state.intermission_active and not state.win_sequence_active
            and not _sp.get("medley") and not state.ff_intro_started_at)


def whm_waiting():
    """2026-11-26 (operator): a "Wait, how much?" round opens on its intro over silence, and no new song
    loads until the intro has played and the first question is being asked (a song used to load first
    and start its "Who is this?" before the intro cut in). True from the round's start until then."""
    return (state.round_type == "wait_how_much" and state.show_phase in ("intro", "live")
            and not state.intermission_active and not state.win_sequence_active
            and _sp.get("asked_tc", None) is None)


def price_round_live():
    """A "Wait, how much?" round is mid-play: drivers/price_game_engine.py plays only a short stinger
    per question and skips the strobe intro after the first; songs change quietly (auto_dj_engine)."""
    return (state.round_type == "wait_how_much" and state.show_phase == "live"
            and not state.intermission_active and not state.win_sequence_active)


def whm_light_phase():
    """The up lights' script for a "Wait, how much?" round (2026-12-18, operator; drivers/lighting_engine.py
    ::_render_whm): "intro" (white crash -> green -> black), "dark" (intro over, first question not up yet),
    "question" (slow fade to white), "between" (fade into the music's pattern). None = the normal show."""
    if not price_round_live():
        return None
    if state.ff_intro_started_at and state.ff_intro_kind == "whm":
        return "intro"
    if state.mode == state.MODE_GAME or state.price_game_active:
        return "question"
    if _sp.get("asked_tc") is None:
        return "dark" if _sp.get("intro_done") else None
    return "between"


def price_round_card():
    """Phones between price questions: which question is next."""
    if not price_round_live():
        return None
    return {"next": min(state.round_special_count + 1, state.round_song_limit or 1),
            "of": state.round_song_limit}


def ff_intro_active():
    return bool(state.ff_intro_started_at)


def ff_intro_skip(why):
    """Red panel button / NEXT TRACK during the Fastest Finger / "Wait, how much?" intro: start the
    round's game now."""
    if ff_intro_active():
        print(f"[ROUND] {state.round_name} intro ended by {why}.")
        _sp["intro_skip"] = True


def song_questions_on():
    """The normal per-song questions ("Who is this?" + the song's own) run in trivia rounds only, and
    never while a solo challenge is being played."""
    from drivers import solo_challenge
    if solo_challenge.active():
        return False
    if night_over():
        return False
    if state.setup_blank:
        return False    # STOP GAME / START NEW GAME: panels dark, music only -- no hidden questions (2026-12-12)
    from drivers import show_runner
    if show_runner.spin_owed():
        return False    # the round's opening wheel spin comes first (2026-12-12)
    return state.round_type == "trivia" or state.show_phase != "live"


def night_over():
    """The night has ended (2026-11-22): the last round is done (its win celebration may still be
    running), the outro is on, or the after-show background music is playing. No more questions."""
    return state.show_phase == "outro" or bool(state.show_background) or rounds_exhausted()


def _default_count(rtype):
    if rtype == "wait_how_much":
        return int(config.ROUND_PRICE_QUESTIONS_DEFAULT)
    if rtype == "fastest_finger":
        try:
            from drivers import medley_engine
            return int(medley_engine.options().get("songs") or config.MEDLEY_DEFAULT_SONGS)
        except Exception:
            return int(config.MEDLEY_DEFAULT_SONGS)
    return 0


def _apply_trivia(spec):
    goal = int(spec.get("goal") or 0)
    if goal > 0:
        state.game_win_score = goal
    state.round_type = "trivia"
    state.round_goal = int(state.game_win_score)
    limit = int(spec.get("songs") or 0)
    state.round_song_limit = limit if limit > 0 else estimate_song_limit(state.round_goal)


def _spec_for(index):
    rounds = state.rounds
    if rounds:
        if 0 <= index < len(rounds):
            return dict(rounds[index] or {})
        return {}
    return {}


def rounds_exhausted():
    """The show lists its rounds and every one has been played: the night ends after the last."""
    return bool(state.rounds) and state.round_index >= len(state.rounds)


def estimate_song_limit(goal):
    est = max(1, int(config.ROUND_POINTS_PER_SONG_ESTIMATE))
    return int(math.ceil(max(1, goal) / est)) + int(config.ROUND_SAFETY_SONGS)


def begin_round():
    """Applies the current round's spec (goal, song limit) and starts counting its songs. Safe to call
    more than once for the same round."""
    spec = _spec_for(state.round_index)
    rtype = str(spec.get("type") or "trivia")
    if rtype not in SUPPORTED_TYPES:
        print(f"[ROUND] Round type {rtype!r} isn't built yet -- running it as trivia.")
        rtype = "trivia"
    _reset_special()
    state.round_solo_game = SOLO_GAMES.get(rtype, "")
    if rtype in SOLO_GAMES:
        rtype = "solo_challenge"
    if rtype == "trivia":
        _apply_trivia(spec)
    elif rtype == "solo_challenge":
        state.round_type = rtype
        state.round_goal = 0          # the host launches the challenge; its result ends the round
        state.round_song_limit = 0
    elif rtype == "wait_how_much":
        goal = int(spec.get("goal") or 0)
        if goal > 0:
            state.game_win_score = goal
        state.round_type = rtype
        state.round_goal = int(state.game_win_score)   # first to the goal, or most points after N questions
        n = int(spec.get("songs") or 0)
        state.round_song_limit = n if n > 0 else _default_count(rtype)
    else:
        state.round_type = rtype
        state.round_goal = 0          # no goal: most points after the last question / clip wins
        n = int(spec.get("songs") or 0)
        state.round_song_limit = n if n > 0 else _default_count(rtype)
        if rtype == "fastest_finger":
            # 2026-12-12 (operator): fewer than this and the round is over before it gets going
            state.round_song_limit = max(state.round_song_limit, int(config.FF_MIN_CLIPS))
    state.round_name = str(spec.get("name") or f"Round {state.round_index + 1}")
    if _prog["idx"] != state.round_index or state.round_index == 0 and not state.round_results:
        _prog["idx"], _prog["began"] = state.round_index, time.time()
        _mark_round_start()
        if state.round_index == 0:
            _prog["done"] = {}
            _prog["show_began"] = _prog["began"]
            state.show_ended_at = 0.0
    state.round_start_transition = state.transition_count
    state.round_wheel_pending = bool(spec.get("wheel")) and rtype == "trivia"
    _apply_decade(spec)
    if rtype == "trivia":
        print(f"[ROUND] {state.round_name} (trivia): first to {state.round_goal}, "
              f"{state.round_song_limit} songs max{', opens with a wheel spin' if state.round_wheel_pending else ''}.")
    elif rtype == "solo_challenge" and state.round_solo_game == "cliffhanger":
        print(f"[ROUND] {state.round_name} (Cliffhanger): straight into the pregame.")
    elif rtype == "solo_challenge":
        print(f"[ROUND] {state.round_name} (solo challenge{': ' + state.round_solo_game if state.round_solo_game else ''}): "
              f"waiting for the host to pick a team{'' if state.round_solo_game else ' + game'}.")
    else:
        print(f"[ROUND] {state.round_name} ({rtype}): {state.round_song_limit} {UNITS[rtype]}s, " + (f"first to {state.round_goal} or " if state.round_goal else "") + "most points wins.")


def _apply_decade(spec):
    """The round's declared decade (2026-11-21): its wheel spin lands there and its songs come from
    it (deck_orchestrator's show filter + drivers/show_runner.py). "" = any decade in the show's range."""
    from drivers import show_library
    dec = spec.get("decade") if spec.get("decade") in show_library.DECADES else ""
    state.round_decade = dec
    if state.show_background:
        return      # after the outro: background music keeps its own (unfiltered) picks
    state.show_allowed_decades = [dec] if dec else list(state.show_base_decades)
    if dec:
        print(f"[ROUND] {state.round_name or 'Round'}: songs from the {dec}.")
    try:
        from drivers import show_runner
        show_runner.round_changed()     # the song cued for later may be from another decade
    except Exception as e:
        print(f"[ROUND] Re-cue for the round's decade failed: {e}")


def reset_for_show(show):
    """A new night: load the show's round list and start round 1."""
    state.rounds = [dict(r) for r in ((show or {}).get("rounds") or []) if isinstance(r, dict)]
    state.round_index = 0
    state.round_results = []
    state.last_round_reason = ""
    begin_round()


_round_start = {"idx": -1, "scores": {}}


def _mark_round_start():
    """Every team's round + night points as this round began (RESUME, 2026-12-15: a game round cut
    mid-game restarts from its beginning with these put back)."""
    _round_start["idx"] = state.round_index
    _round_start["scores"] = {pid: [int(p.get("score", 0) or 0), int(state.show_cumulative_scores.get(pid, 0))]
                              for pid, p in state.quiz_players.items()}


def snapshot():
    """Where the night is in its round list, for RESUME LAST SHOW / backup takeover
    (drivers/failover_engine.py). "between" = the round just ended (win celebration or intermission):
    its scores are already folded into the night totals and round_index already points at the next."""
    return {"index": state.round_index, "results": list(state.round_results),
            "last_reason": state.last_round_reason, "songs": songs_in_round(),
            "between": bool(state.win_sequence_active or state.intermission_active),
            "start_scores": (dict(_round_start["scores"]) if _round_start["idx"] == state.round_index else {})}


def restore(snap, undo_game_points=False):
    """RESUME LAST SHOW / backup takeover (2026-11-23): pick the round list up at the round that was
    running (from its start; a trivia round keeps its song count), or at the next one if the restart
    came between rounds. Called after the show is loaded and the players restored. A report from
    before rounds were saved (no "rounds") leaves round 1 as it is."""
    if not isinstance(snap, dict):
        return
    try:
        index = max(0, int(snap.get("index") or 0))
    except (TypeError, ValueError):
        index = 0
    if state.rounds:
        index = min(index, len(state.rounds) - 1)
    between = bool(snap.get("between"))
    state.round_index = index
    state.round_results = [r for r in (snap.get("results") or []) if isinstance(r, dict)][-50:]
    state.last_round_reason = str(snap.get("last_reason") or "")
    if between:
        for player in state.quiz_players.values():
            player["score"] = 0     # already in the night totals
    elif undo_game_points and isinstance(snap.get("start_scores"), dict):
        # RESUME (2026-12-15, operator): a game round (Fastest Finger, Cliffhanger, Tipsy Simon,
        # Wait how much?) cut mid-game starts over -- its points so far are taken back.
        start = snap["start_scores"]
        for pid, player in state.quiz_players.items():
            rnd, cum = (start.get(pid) or [0, state.show_cumulative_scores.get(pid, 0)])[:2]
            player["score"] = int(rnd)
            state.show_cumulative_scores[pid] = int(cum)
        print("[ROUND] Resume: the game round starts over -- points back to where they were at its start.")
    _prog["idx"] = -1           # begin_round() marks the round's start scores afresh
    begin_round()
    songs = 0
    if not between and state.round_type == "trivia":
        try:
            songs = max(0, int(snap.get("songs") or 0))
        except (TypeError, ValueError):
            songs = 0
        if songs:
            state.round_start_transition = state.transition_count - songs
            state.round_wheel_pending = False   # its opening spin already happened
    print(f"[ROUND] Resumed at {state.round_name} (round {index + 1}"
          f"{' of ' + str(len(state.rounds)) if state.rounds else ''})"
          + (f", {songs} song(s) already played" if songs else "")
          + (" -- the last round had just ended" if between else "") + ".")


def songs_in_round():
    return max(0, state.transition_count - state.round_start_transition)


def _leader():
    """Player id with the most raw ROUND points (ties: whoever joined first), or None if nobody scored."""
    best_id, best = None, 0
    for pid, p in state.quiz_players.items():
        if p.get("score", 0) > best:
            best_id, best = pid, p.get("score", 0)
    return best_id


def note_round_end(reason, winner_id):
    """win_sequence_engine.start(): record the finished round and move on to the next one."""
    from drivers import player_profile
    rows = sorted(state.quiz_players.items(), key=lambda kv: kv[1].get("score", 0), reverse=True)
    winner = state.quiz_players.get(winner_id) or {}
    state.round_results.append({
        "n": state.round_index + 1, "name": state.round_name, "type": state.round_type,
        "reason": reason, "goal": state.round_goal, "songs": songs_in_round(),
        "winner": winner.get("name") or winner.get("initials") or "",
        "board": [{"player_id": pid, "name": p.get("name") or p.get("initials", "???"),
                   "emoji": p.get("emoji") or player_profile.DEFAULT_EMOJI,
                   "score": p.get("score", 0)} for pid, p in rows[:10] if p.get("score", 0) > 0],
    })
    del state.round_results[:-50]
    state.last_round_reason = reason
    if _prog["began"]:
        kind = state.round_solo_game or state.round_type
        _prog["done"].setdefault(kind, []).append(time.time() - _prog["began"])
    state.round_index += 1


def end_round(reason):
    """Ends the running round now with the leader on raw points as its winner (nobody scored: no
    winner, straight to the intermission)."""
    if (state.win_sequence_active or state.intermission_active or state.game_winner_player_id
            or state.win_pending_player_id):
        return False
    from drivers import win_sequence_engine
    win_sequence_engine.start(_leader(), reason=reason)
    return True


# GO TO ROUND (2026-11-29, rehearsal): jump the live show to round `index` (0-based). Between rounds it
# starts at once; mid-round the running round ends (its leader wins it) and the jump skips the break.
_jump = {"to": None}


def goto_round(index):
    """Returns (ok, message)."""
    if state.show_phase != "live":
        return False, "No show is live."
    if not state.rounds or not (0 <= index < len(state.rounds)):
        return False, f"This show has rounds 1-{len(state.rounds)}."
    from drivers import win_sequence_engine
    try:
        # A question set still running would keep the next round's pregame from coming up (a normal break
        # lets it finish; the jump skips the break).
        from inputs import gamepad
        gamepad.cancel_question()
    except Exception as e:
        print(f"[ROUND] GO TO ROUND: couldn't cancel the question: {e}")
    if state.intermission_active:
        state.round_index = index
        win_sequence_engine._end_intermission(f"operator: go to round {index + 1}")
        return True, ""
    _jump["to"] = index
    if not (state.win_sequence_active or state.game_winner_player_id):
        win_sequence_engine.start(_leader(), reason="operator")
    print(f"[ROUND] GO TO ROUND {index + 1}: ending this round, then straight there.")
    return True, ""


def take_jump():
    """drivers/win_sequence_engine.py, as the break would start: the round GO TO ROUND asked for."""
    to, _jump["to"] = _jump["to"], None
    return to


def _fall_back_to_trivia(why):
    print(f"[ROUND] {state.round_name}: {why} -- playing it as a standard trivia round instead.")
    state.set_message("TRIVIA ROUND INSTEAD", 2.0)
    _apply_trivia(_spec_for(state.round_index))
    state.round_start_transition = state.transition_count


def _update_price_round(now):
    """"Wait, how much?": Price Game questions (local bank) back to back until the round's question
    count, or someone reaches the goal. The playlist plays on underneath (see holds_song())."""
    from drivers import price_game_engine, deck_orchestrator
    if _sp["asking"]:
        if state.mode == state.MODE_GAME:
            _sp["saw_game"] = True
            return
        if state.price_game_active:
            return      # strobe / banner intro still running
        _sp["asking"] = False
        _sp["next_at"] = now + config.ROUND_PRICE_GAP_SECONDS
        if _sp["saw_game"]:
            state.round_special_count += 1
            print(f"[ROUND] {state.round_name}: price question {state.round_special_count}"
                  f"/{state.round_song_limit} done.")
            if state.round_special_count >= state.round_song_limit:
                end_round("questions")
            return
        _sp["fails"] += 1   # the intro ran but no question could be shown
        if _sp["fails"] >= 3:
            print(f"[ROUND] {state.round_name}: no price questions available -- ending the round.")
            end_round("questions")
        return
    if state.mode != state.MODE_DJ or state.medley_active or deck_orchestrator.has_pending_move():
        return
    if now < _sp["next_at"]:
        return
    if state.ff_intro_started_at:
        # The round's intro (waitHowMuch.wav + words): hold until red / NEXT TRACK / the hold time.
        # The playlist comes back up as the jingle ends -- no silence while the board holds.
        # 2026-11-26: the music no longer comes back as the jingle ends -- silence until the first
        # question, when the round's first song loads.
        el = now - state.ff_intro_started_at
        last = max(w[0] for w in config.WHM_INTRO_WORDS)
        if not (_sp["intro_skip"] or el >= last + config.FF_INTRO_HOLD_SECONDS):
            return
        _end_ff_intro()
        _sp["intro_done"] = True
    if _sp["asked_tc"] is None and not _sp.get("intro_done"):
        # Round start: straight into the intro (2026-11-26) -- no song is let in first.
        if now < _sp["began_at"] + config.WHM_INTRO_DELAY_SECONDS or state.mystery_active:
            return
        _begin_ff_intro(now, "whm")
        return
    if _sp["asked_tc"] is None and not _sp.get("song_in"):
        # Intro done: NOW the round's first song comes in (from silence), and the first question
        # follows as soon as that crossfade has finished.
        _sp["song_in"] = True
        _restore_song_under_intro()
        return
    first = _sp["asked_tc"] is None
    _sp["asked_tc"] = state.transition_count
    # After the intro the playlist just plays on like a jukebox: no strobe, no game music.
    price_game_engine.start_price_game_from_bank(quick=True, music=False)
    if state.price_game_active or state.mode == state.MODE_GAME:
        _sp.update(asking=True, saw_game=state.mode == state.MODE_GAME, asked_at=now)
        state.set_message(f"QUESTION {state.round_special_count + 1} OF {state.round_song_limit}", 1.5)
    else:
        _sp["fails"] += 1
        _sp["next_at"] = now + config.ROUND_PRICE_GAP_SECONDS
        if _sp["fails"] >= 3:
            print(f"[ROUND] {state.round_name}: no price questions available -- ending the round.")
            end_round("questions")


def _begin_ff_intro(now, kind="ff"):
    """Board wipes dark, the intro jingle plays (fastestFinger.wav / waitHowMuch.wav), the marquee runs
    its outer-edge chase and the words land on cue (graphics/matrix_canvas.py::_draw_ff_intro). The
    song underneath is faded out."""
    from audio.audio_engine import play_random_game_music
    from drivers import deck_orchestrator, midi_driver
    state.ff_intro_started_at = now
    state.ff_intro_kind = kind
    _sp["intro_skip"] = False
    try:
        deck_orchestrator.dj_engine.ramp_volume("deck1" if state.active_deck == 1 else "deck2", 0.0, 0.8)
    except Exception as e:
        print(f"[ROUND] Fastest Finger intro: deck fade failed: {e}")
    midi_driver.tween_channel_faders_to(0, 0.8)
    play_random_game_music(config.WHM_INTRO_SOUND if kind == "whm" else config.FF_INTRO_SOUND)
    print(f"[ROUND] {state.round_name}: {'Wait, how much?' if kind == 'whm' else 'Fastest Finger'} intro.")
    _sp["whm_song"] = None
    if kind == "whm" and state.round_decade:
        # 2026-11-22: the round opens on a NEW song from its decade as the jingle ends (cued now so it
        # is decoded by then), not the old song faded back up.
        try:
            from drivers import show_runner
            path = show_runner.next_round_song()
        except Exception as e:
            print(f"[ROUND] Intro: no {state.round_decade} song picked: {e}")
            path = None
        if path and path != state.now_playing_path:
            _sp["whm_song"] = path
            deck_orchestrator.set_cued_track(path)


def _restore_song_under_intro():
    """"Wait, how much?" jingle ending: a fresh song from the round's decade crossfades in (picked at
    the intro's start); with no decade, the playlist song (faded for it) comes straight back up."""
    from drivers import deck_orchestrator, midi_driver
    midi_driver.tween_channel_faders_to(state.music_volume, config.WHM_INTRO_MUSIC_BACK_SECONDS)
    path = _sp.pop("whm_song", None)
    if not deck_orchestrator.has_pending_move():
        # 2026-11-26: always a NEW song (the round's decade pick, else the playlist's next), after the
        # intro -- the song that was faded for the jingle never comes back.
        if path and path != state.now_playing_path:
            deck_orchestrator.set_cued_track(path)
        deck_orchestrator.trigger_quiet_move()     # seamless: no banner / wipe over the intro board
        from drivers import auto_dj_engine
        auto_dj_engine.notify_manual_track_move()
        print(f"[ROUND] {state.round_name}: intro done -- the round's first song comes in"
              f"{' (' + state.round_decade + ')' if path else ''}, then the first question.")
        return
    try:
        deck_orchestrator.dj_engine.ramp_volume("deck1" if state.active_deck == 1 else "deck2", 1.0,
                                                config.WHM_INTRO_MUSIC_BACK_SECONDS)
    except Exception as e:
        print(f"[ROUND] Intro: deck restore failed: {e}")
    print(f"[ROUND] {state.round_name}: jingle ending -- playlist back up.")


def _end_ff_intro():
    from audio.audio_engine import fade_out_game_music
    from drivers import deck_orchestrator, midi_driver
    state.ff_intro_started_at = 0.0
    fade_out_game_music(600)
    midi_driver.tween_channel_faders_to(state.music_volume, 1.0)
    if state.ff_intro_kind == "whm" and not whm_waiting():
        try:    # the song was faded for the jingle; bring it back (the medley replaces it in Fastest Finger)
            deck_orchestrator.dj_engine.ramp_volume("deck1" if state.active_deck == 1 else "deck2", 1.0, 1.0)
        except Exception as e:
            print(f"[ROUND] Intro: deck restore failed: {e}")


def _update_medley_round(now):
    """Fastest Finger: the intro, then one Dance Medley (with its TRUE/FALSE game) of the round's clip
    count; the round ends when the medley does (medley_finished)."""
    if state.ff_intro_started_at:
        last = max(w[0] for w in config.FF_INTRO_WORDS)
        if _sp["intro_skip"] or now - state.ff_intro_started_at >= last + config.FF_INTRO_HOLD_SECONDS:
            _end_ff_intro()
            from drivers import medley_engine
            medley_engine.release_hold()
            state.set_message("FASTEST FINGER!", 2.0)
        return
    if _sp["medley"] or now < _sp["began_at"] + config.ROUND_SPECIAL_START_DELAY_SECONDS or now < _sp["retry_at"]:
        return
    if state.mode != state.MODE_DJ or state.price_game_active or state.mystery_active:
        _sp["retry_at"] = now + 1.0
        return
    from drivers import medley_engine
    state.medley_game_enabled = True    # the round IS the medley game
    from drivers import show_runner
    # 2026-11-24: the show's decades, and its playlist songs win close picks
    r = medley_engine.start(songs=state.round_song_limit, hold=True, decades=show_runner.show_decades(),
                            prefer=[t["path"] for t in show_runner.upcoming_tracks()], ff=True)
    if r.get("ok"):
        _sp["medley"] = True
        state.round_song_limit = int(r.get("tracks") or state.round_song_limit)
        print(f"[ROUND] {state.round_name}: Fastest Finger medley planned, {state.round_song_limit} clips.")
        _begin_ff_intro(now)
        return
    err = str(r.get("error") or "")
    if "mixable" in err:
        _fall_back_to_trivia(f"no medley possible ({err})")
    else:
        _sp["retry_at"] = now + 2.0     # transition in progress etc.: try again shortly


_pending_handoff = {"on": False}


def medley_finished(handoff=True):
    """drivers/medley_engine.py::_finish: the round's medley is over (played out, the host ended the
    vocal-drop bed, or the operator moved on) -- the leader on points takes the round. The winner is
    announced BEFORE the next song starts: returns True when the medley's hand-off to the next song is
    deferred until the win celebration's applause is over (_maybe_handoff)."""
    if state.round_type != "fastest_finger" or not _sp.get("medley"):
        return False
    _sp["medley"] = False
    if state.ff_intro_started_at:
        _end_ff_intro()
    state.round_special_count = state.round_song_limit
    ended = end_round("medley")
    if ended and handoff:
        _pending_handoff["on"] = True
        return True
    return False


def _maybe_handoff():
    if not _pending_handoff["on"]:
        return
    if state.win_sequence_active and state.win_sequence_phase in ("duck", "applause"):
        return
    _pending_handoff["on"] = False
    from drivers import deck_orchestrator
    state.tempo_operator_set = False
    deck_orchestrator.trigger_track_move("next")
    print("[ROUND] Fastest Finger winner announced -- on to the next song.")


def end_solo_round(team, won, delta, challenge):
    """drivers/solo_challenge.py: a solo-challenge ROUND's challenge is over -- the round ends (no
    celebration; straight to the intermission, or the outro after the last round)."""
    if state.round_type != "solo_challenge" or state.intermission_active or state.win_sequence_active:
        return
    from drivers import win_sequence_engine
    win_sequence_engine.start(None, reason="solo")
    if state.round_results:
        state.round_results[-1].update(winner=team if won else "",
                                       solo={"team": team, "won": bool(won), "delta": delta, "challenge": challenge})


def update(now):
    """Per frame (drivers/show_engine.py::update): ends the round when its songs have run out, and runs
    the non-trivia rounds' own questions."""
    _maybe_handoff()
    if state.ff_intro_started_at and (state.show_phase != "live"
                                      or (state.ff_intro_kind == "ff" and not state.medley_active)
                                      or (state.ff_intro_kind == "whm" and state.round_type != "wait_how_much")):
        _end_ff_intro()     # show stopped / medley gone / round changed mid-intro
    if state.show_phase != "live" or state.show_background:
        return
    if state.intermission_active or state.win_sequence_active or state.game_winner_player_id:
        return
    from drivers import solo_challenge
    if state.round_type == "solo_challenge" and state.round_solo_game == "cliffhanger":
        from drivers import cliffhanger_engine
        if not solo_challenge.active():
            cliffhanger_engine.pregame_tick(now)    # a Cliffhanger round opens on its pregame
        cliffhanger_engine.auto_tick(now)           # AUTO HOST (2026-11-23), when switched on
        return
    if (state.round_type == "solo_challenge" and state.round_solo_game == "simon"
            and not solo_challenge.active()):
        from drivers import simon_round
        simon_round.maybe_begin(now, _sp.get("began_at", now))    # 2026-12-12: starts on its own
    if solo_challenge.active() or state.round_type == "solo_challenge":
        return      # a challenge holds everything; a solo round waits for the host
    if state.round_type == "wait_how_much":
        _update_price_round(now)
        return
    if state.round_type == "fastest_finger":
        _update_medley_round(now)
        return
    limit = state.round_song_limit
    if limit <= 0 or not state.quiz_players:
        return
    n = songs_in_round()
    if n < limit:
        return
    over = n > limit    # the next song already started: don't wait for a quiet moment
    duration = state.now_playing_duration or 0
    started = state.now_playing_started_at or 0
    near_end = bool(duration and started and now - started >= duration - config.ROUND_END_BEFORE_SONG_END_SECONDS)
    if over or (near_end and state.mode == state.MODE_DJ):
        print(f"[ROUND] {state.round_name}: out of songs ({n}/{limit}) -- ending it on points.")
        end_round("songs")


def status():
    """Admin card / API."""
    songs = songs_in_round()
    night = []
    for pid, p in state.quiz_players.items():
        night.append({"name": p.get("name") or p.get("initials", "???"),
                      "round": p.get("score", 0),
                      "night": state.show_cumulative_scores.get(pid, 0) + p.get("score", 0)})
    night.sort(key=lambda r: r["night"], reverse=True)
    nxt = _spec_for(state.round_index)
    if state.round_type == "fastest_finger":
        songs = state.medley_pos if state.medley_active else state.round_special_count
    elif state.round_type != "trivia":
        songs = state.round_special_count
    return {
        "round_number": state.round_index + 1, "name": state.round_name, "type": state.round_type,
        "solo_game": state.round_solo_game if state.round_type == "solo_challenge" else "",
        "unit": UNITS.get(state.round_type, "song"),
        "goal": state.round_goal, "songs_played": songs, "song_limit": state.round_song_limit,
        "in_intermission": bool(state.intermission_active),
        "planned": [{"name": r.get("name") or f"Round {i + 1}", "type": r.get("type") or "trivia"}
                    for i, r in enumerate(state.rounds)],
        "next": nxt, "exhausted": rounds_exhausted(),
        "results": state.round_results[-10:], "night": night[:10],
    }


# ------------------------------------------------------------------ progress (2026-11-24)
# The remote's "where are we" line: round N of M, its type, rounds to go, minutes left in this round and
# the show's estimated finish. Rounds already played tonight are the best guide for the ones to come
# (a small or slow crowd makes trivia rounds longer); before that, the self test's numbers
# (show_library.preview_estimates). A trivia round in progress is projected from the leader's pace.
_prog = {"idx": None, "began": 0.0, "done": {}, "show_began": 0.0}
_TYPE_LABEL = {"trivia": "Trivia", "wait_how_much": "Wait, how much?", "fastest_finger": "Fastest Finger",
               "simon": "Tipsy Simon", "cliffhanger": "Cliffhanger", "solo_challenge": "Solo challenge"}


def _kind(spec):
    return str((spec or {}).get("type") or "trivia")


def _default_seconds(kind, spec):
    from drivers import show_library, show_runner, auto_dj_engine
    e = show_library.preview_estimates()
    if kind == "trivia":
        goal = int(spec.get("goal") or 0) or int(state.game_win_score or 1000)
        songs = max(1, math.ceil(goal / max(1, e["trivia_pps"])))
        if int(spec.get("songs") or 0) > 0:
            songs = min(songs, int(spec["songs"]))
        lens = []
        for t in show_runner.upcoming_tracks()[:12]:
            try:
                lens.append(auto_dj_engine.planned_length(t["path"], float(t.get("duration") or 0)))
            except Exception:
                pass
        avg = (sum(lens) / len(lens)) if lens else 230.0
        q = min(avg, e["trivia_quiz_s"])
        return songs * (q + (avg - q) * e["linger"] / 100.0)
    if kind == "wait_how_much":
        n = int(spec.get("songs") or 0) or config.ROUND_PRICE_QUESTIONS_DEFAULT
        return e["whm_s"] * n / 10.0 + 30
    if kind == "fastest_finger":
        return e["ff_min"] * 60
    if kind == "cliffhanger":
        return e["cliff_min"] * 60
    return e["simon_min"] * 60


def _estimate(kind, spec):
    """(seconds, from tonight?) for a whole round of this kind."""
    done = _prog["done"].get(kind)
    if done:
        return sum(done) / len(done), True
    return _default_seconds(kind, spec), False


def progress(now=None):
    """The remote's progress bars, plus the whole-night bar when a night of shows is running (2026-12-04)."""
    from drivers import show_engine
    now = now or time.time()
    out = _progress(now)
    try:
        out["night"] = show_engine.night_progress(now, out.get("show_left_s") if out.get("round") else None)
    except Exception as exc:
        print(f"[ROUNDS] Night progress failed: {exc!r}")
        out["night"] = None
    return out


def show_over():
    """The show in hand has ended: its outro or the after-show background music (not an encore)."""
    return state.show_ended_at > 0 and (state.show_phase == "outro" or bool(state.show_background))


def _progress(now):
    from drivers import win_sequence_engine, show_library
    rounds = list(state.rounds or [])
    phase = state.show_phase
    out = {"ok": True, "phase": phase, "rounds": len(rounds)}
    if state.night_break:               # between two shows of a night: only the night bar means anything
        out["night_break_left_s"] = round(win_sequence_engine.get_intermission_remaining_seconds(now))
        return out
    if rounds and show_over():
        # 2026-12-12: the show is done (outro / after-show music) -- full bars and the time it ended,
        # not a forecast for a round that already finished.
        began = _prog["show_began"]
        out.update({"ended": True, "ended_at": state.show_ended_at, "round": len(rounds), "rounds_left": 0,
                    "type": "", "type_label": "", "name": "", "in_break": False, "category": "",
                    "round_left_s": 0, "show_left_s": 0, "finish_at": state.show_ended_at,
                    "part_elapsed_s": 1, "marks_s": [], "basis": "",
                    "show_elapsed_s": round(max(1.0, state.show_ended_at - began)) if began else 1})
        return out
    if not rounds or phase not in ("intro", "live"):
        return out
    e = show_library.preview_estimates()
    inter = max(1, int(state.intermission_minutes or e["intermission_min"])) * 60
    idx = min(state.round_index, len(rounds) - 1)
    spec = _spec_for(idx)
    kind = _kind(spec)
    est, tonight = _estimate(kind, spec)
    in_break = bool(state.intermission_active)
    basis = "tonight's rounds" if tonight else "self-test averages"
    if phase == "intro":
        cur_left = e["intro_min"] * 60 + est
    elif in_break:
        cur_left = win_sequence_engine.get_intermission_remaining_seconds(now)
    else:
        el = now - (_prog["began"] or now)
        cur_left = max(30.0, est - el)
        if state.win_sequence_active or state.game_winner_player_id:
            cur_left = 20.0
        elif state.round_type == "trivia" and state.round_goal:
            lead = max((int(p.get("score", 0) or 0) for p in state.quiz_players.values()), default=0)
            if lead >= 100 and el > 90:
                cur_left = max(20.0, el * (state.round_goal - lead) / lead)
                basis = "the leader's pace"
        elif state.round_type == "wait_how_much" and state.round_special_count and state.round_song_limit:
            n, tot = state.round_special_count, state.round_song_limit
            cur_left = max(15.0, el / n * (tot - n))
            basis = "questions so far"
        elif state.medley_active and state.medley_count:
            cur_left = max(15.0, est - el)
    # Remote's progress bars (2026-11-30): time already spent on the part in hand and on the whole show.
    if phase == "intro":
        part_el = 0.0
    elif in_break:
        part_el = max(0.0, inter - cur_left)
    else:
        part_el = max(0.0, now - _prog["began"]) if _prog["began"] else 0.0
    if phase == "intro":
        show_el = 0.0
    elif _prog["show_began"]:
        show_el = max(0.0, now - _prog["show_began"])
    else:                            # app restarted mid-show: what the finished rounds should have taken
        show_el = part_el + sum(_estimate(_kind(_spec_for(j)), _spec_for(j))[0] + inter for j in range(idx))
    marks = []                       # seconds from now at which each later round starts
    total = cur_left
    first_future = idx + 1
    if in_break:
        marks.append(total)
        total += est                 # the round after this break
    for j in range(first_future, len(rounds)):
        sp = _spec_for(j)
        marks.append(total + inter)
        total += inter + _estimate(_kind(sp), sp)[0]
    if not in_break and phase == "live" and idx < len(rounds) - 1:
        pass                         # (the break after this round is counted with the next round above)
    total += e["outro_min"] * 60
    out.update({
        "round": idx + 1, "type": kind, "type_label": _TYPE_LABEL.get(kind, kind),
        "name": str(spec.get("name") or f"Round {idx + 1}"),     # (during a break: the coming round)
        "in_break": in_break, "rounds_left": len(rounds) - (idx + 1),
        "round_left_s": round(cur_left), "show_left_s": round(total), "finish_at": now + total,
        "part_elapsed_s": round(part_el), "show_elapsed_s": round(show_el), "marks_s": [round(m) for m in marks],
        "basis": basis, "category": _round_category(spec, in_break),
    })
    return out


def _round_category(spec, in_break):
    """What the round is about, for the host's leaderboard stats (2026-11-28): a category round's label
    ("80s Rock"), else the round's decade, else the show's decade range."""
    short = lambda d: d[2:] if len(d) == 5 and d[:2] in ("19", "20") and d[:4] < "2000" else d
    if not in_break and state.category_round:
        return str(state.category_round.get("label") or "")
    dec = (spec or {}).get("decade") or ("" if in_break else state.round_decade)
    if dec:
        return short(dec)
    base = list(state.show_base_decades or [])
    if base and len(base) < 8:
        return short(base[0]) if len(base) == 1 else f"{short(base[0])} to {short(base[-1])}"
    return "any decade"
