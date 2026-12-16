"""drivers/simon_round.py
Tipsy Simon ROUND (2026-12-12, operator spec).

  1. The round begins after the intermission with the usual song-change transition and GET READY.
     When that has cleared, the music fades out and the Simon jingle plays with "IT'S SIMON!" on top
     (drivers/simon_engine.py::enter_simon_round).
  2. The jingle ends: a song from the round's playlist starts right away, well under
     (config.SIMON_ROUND_MUSIC_DUCK_PCT). The board shows "1 UP" on top and "GO!" on panel 3, the
     marquee around panel 3 blinks green, the other panels are blank: green starts the game.
  3. Simon plays until a miss (or no input). Beeps loud, music under.
  4. The game is over (2026-12-13, operator): the music comes back up to the master volume, then
       [a new best by another team: "<champion> / DETHRONED!" on panels 1+2, white light spreading
        out from the top and bottom of their marquee, flashing, wiping out]
       the team on top, the score counting up with a ding a round (100 x rounds cleared), a moment,
       GAME OVER flashing three times on panels 3+4, then NEW PLAYER? -- NO on panel 5 (yellow button),
       YES on panel 6 (blue button), or the host's panel. YES = another game (GO! again), NO = the
       round is over: every team gets its best game's points, and on to the intermission / show end.
  5. The host's Simon panel (web/static/simon.html) says which team is at the controls -- any time up to
     the NEW PLAYER? answer, so a team can take credit for a game after it ends.

Phones follow along through solo_challenge.public_view() (team, round, points so far, a cheer).
"""
import time

import config
from state import state

# phase: "" | "jingle" | "go" | "playing" | then the game-over stages "dethroned" | "tally" | "gameover" | "newplayer"
# played = the round already had its game; games = the finished games [{"pid", "rounds", "points"}]
_r = {"phase": "", "song": None, "go_at": 0.0, "played": None, "games": [], "pid": "", "dings": 0}
_POST = ("dethroned", "tally", "gameover", "newplayer")


def live():
    """A Tipsy Simon round's game is running (jingle through the score screen)."""
    return bool(_r["phase"]) and state.mode == state.MODE_SIMON and state.simon_source == "round"


def phase():
    return _r["phase"]


def _duck_target():
    return max(0.0, float(state.music_volume) * config.SIMON_ROUND_MUSIC_DUCK_PCT)


def _transition_busy(now):
    if now < state.announcement_banner_until:
        return True
    start = state.marquee_transition_start
    if start and now < start + config.MARQUEE_TRANSITION_SECONDS + 1.5:
        return True
    from graphics import matrix_canvas
    return bool(getattr(matrix_canvas, "_board_wipe_started_at", 0.0))


def maybe_begin(now, began_at):
    """drivers/round_engine.py::update, every frame of a Simon round that hasn't started its game."""
    if _r["phase"] or _r["played"] == (state.round_index, began_at):
        return
    from drivers import selftest_engine
    if selftest_engine.active():
        return          # the self test ends solo rounds itself (nobody presses GO)
    waited = now - began_at
    if waited < config.SIMON_ROUND_START_DELAY:
        return
    if _transition_busy(now) and waited < config.SIMON_ROUND_START_WAIT_MAX:
        return
    if state.mode != state.MODE_DJ or state.medley_active or state.price_game_active or state.mystery_active:
        if waited < config.SIMON_ROUND_START_WAIT_MAX:
            return
    _r["played"] = (state.round_index, began_at)
    begin()


def begin():
    from drivers import midi_driver, simon_engine, solo_challenge
    if not solo_challenge.start_simon_round():
        return
    _r.update(phase="jingle", song=None, go_at=0.0, games=[], pid=solo_challenge.only_team(), dings=0)
    _set_stage("", time.time())
    _label()
    midi_driver.tween_channel_faders_to(0, 0.8)          # the jingle plays alone
    if state.round_decade:
        try:
            from drivers import show_runner
            _r["song"] = show_runner.next_round_song()
        except Exception as e:
            print(f"[SIMON ROUND] No {state.round_decade} song picked: {e}")
    simon_engine.enter_simon_round()
    print(f"[SIMON ROUND] {state.round_name}: Simon jingle -- then a playlist song under the GO! screen.")


def on_jingle_done(now):
    """The jingle ended: a playlist song starts at once, well under the game."""
    from drivers import deck_orchestrator, midi_driver
    _r.update(phase="go", go_at=now)
    try:
        if not deck_orchestrator.has_pending_move():
            path = _r.get("song")
            if path and path != state.now_playing_path:
                deck_orchestrator.set_cued_track(path)
            deck_orchestrator.trigger_quiet_move()
            from drivers import auto_dj_engine
            auto_dj_engine.notify_manual_track_move()
    except Exception as e:
        print(f"[SIMON ROUND] Song start failed: {e}")
    midi_driver.tween_channel_faders_to(_duck_target(), 1.5)
    print("[SIMON ROUND] 1 UP -- GO! (green to start). Music under.")


def on_round_cleared(n):
    _r["phase"] = "playing"
    print(f"[SIMON ROUND] Round {n} cleared -- {_points(n)} points so far.")


def _points(n):
    from drivers import simon_engine
    return simon_engine.round_points(n)


def _name(pid):
    from drivers import solo_challenge
    return solo_challenge.team_name(pid) if pid else ""


def _label():
    """The team at the controls, for the top of the board ("" = 1 UP)."""
    if _r["phase"] in _POST and _r["games"]:
        state.simon_team_label = _name(_r["games"][-1]["pid"])
    else:
        state.simon_team_label = _name(_r["pid"])


def _best(games):
    return max(games, key=lambda g: g["points"]) if games else None


def _set_stage(stage, now):
    if stage in _POST:
        _r["phase"] = stage
    state.simon_stage = stage
    state.simon_stage_at = now
    _r["dings"] = 0


def on_game_over(rounds, points):
    """simon_engine: a miss or no input. Music back to full, then the game-over stages."""
    from drivers import midi_driver
    now = time.time()
    midi_driver.tween_channel_faders_to(float(state.music_volume), 2.0)
    prev = _best(_r["games"])
    game = {"pid": _r["pid"], "rounds": int(rounds), "points": int(points)}
    _r["games"].append(game)
    dethroned = bool(prev and points > prev["points"] and not (game["pid"] and game["pid"] == prev["pid"]))
    state.simon_dethroned_team = (_name(prev["pid"]) or "1 UP") if dethroned else ""
    n = max(1, int(rounds))
    state.simon_tally_step = min(config.SIMON_TALLY_STEP_MAX, config.SIMON_TALLY_COUNT_MAX_SECONDS / n)
    best = _best(_r["games"])
    state.simon_best_label, state.simon_best_points = (_name(best["pid"]) or "1 UP"), best["points"]
    _set_stage("dethroned" if dethroned else "tally", now)
    _label()
    who = _name(game["pid"]) or "1 UP (no team yet)"
    print(f"[SIMON ROUND] Game {len(_r['games'])} over: {who} -- {rounds} round(s) = {points} points"
          + (f"; dethroned {state.simon_dethroned_team}!" if dethroned else "") + ".")


def _ding():
    try:
        from audio.audio_engine import play_processed_sound, raw_ding
        play_processed_sound(raw_ding)
    except Exception as e:
        print(f"[SIMON ROUND] ding failed: {e}")


def _leds(on):
    try:
        from drivers import simon_hardware
        simon_hardware.set_led("yellow", on)
        simon_hardware.set_led("blue", on)
    except Exception:
        pass


def update_final(now):
    """simon_engine.update during simon_phase "final": steps through the game-over stages."""
    st = _r["phase"]
    el = now - state.simon_stage_at
    if st == "dethroned":
        if el >= config.SIMON_DETHRONE_SECONDS:
            _set_stage("tally", now)
    elif st == "tally":
        rounds = _r["games"][-1]["rounds"] if _r["games"] else 0
        step = state.simon_tally_step
        counted = min(rounds, int(el / step))
        while _r["dings"] < counted:            # a ding a round as the score counts up
            _r["dings"] += 1
            _ding()
        if el >= rounds * step + config.SIMON_TALLY_HOLD_SECONDS:
            _set_stage("gameover", now)
    elif st == "gameover":
        if el >= config.SIMON_GAMEOVER_SECONDS:
            _set_stage("newplayer", now)
            print("[SIMON ROUND] NEW PLAYER? -- yellow = NO, blue = YES (or the host's Simon panel).")
    elif st == "newplayer":
        _leds(int(el * 3.0) % 2 == 0)           # the yellow + blue buttons blink
        if el >= config.SIMON_NEW_PLAYER_WAIT_SECONDS:
            answer(False, "no answer")


def on_button(color):
    """simon_engine.poll_hardware: a panel button during the game-over stages."""
    if _r["phase"] == "newplayer" and color in ("yellow", "blue"):
        answer(color == "blue", f"{color} button")


def answer(yes, why=""):
    """NEW PLAYER? -- YES: another game; NO: the round is over. Returns False when not asked yet."""
    if _r["phase"] != "newplayer":
        return False
    _leds(False)
    now = time.time()
    if yes:
        from drivers import midi_driver, simon_engine
        _r.update(phase="go", pid="", go_at=now)
        _set_stage("", now)
        _label()
        simon_engine.round_new_player(now)
        midi_driver.tween_channel_faders_to(_duck_target(), 1.5)
        print(f"[SIMON ROUND] NEW PLAYER: yes ({why}) -- game {len(_r['games']) + 1}, GO! when ready.")
    else:
        print(f"[SIMON ROUND] NEW PLAYER: no ({why}) -- the round is over.")
        _finish()
    return True


def _finish():
    from drivers import simon_engine, solo_challenge
    games = list(_r["games"])
    _r.update(phase="", games=[], pid="")
    _set_stage("", time.time())
    if state.mode == state.MODE_SIMON:
        simon_engine.exit_simon()
    best = _best([g for g in games if g["pid"]]) or _best(games)
    solo_challenge.simon_round_finished(_creditsof(games), best)


def _creditsof(games):
    """Each team's best game this round: {pid: points} (a team that plays twice keeps its best)."""
    out = {}
    for g in games:
        if g["pid"]:
            out[g["pid"]] = max(out.get(g["pid"], 0), g["points"])
    return out


def set_team(pid):
    """The host's Simon panel: the team at the controls. Before / during a game it's that game's team;
    after it (the game-over stages) it changes who gets the game just played. Returns a message or None."""
    if not _r["phase"]:
        return None
    if _r["phase"] in _POST and _r["games"]:
        _r["games"][-1]["pid"] = pid
        best = _best(_r["games"])
        state.simon_best_label, state.simon_best_points = (_name(best["pid"]) or "1 UP"), best["points"]
        msg = f"Game {len(_r['games'])} goes to {_name(pid) or 'nobody'}."
    else:
        _r["pid"] = pid
        msg = f"{_name(pid) or 'Nobody'} is at the controls."
    _label()
    print(f"[SIMON ROUND] Host: {msg}")
    return msg


def tick(now):
    """Per frame while a Simon round's game runs (drivers/solo_challenge.py::update): keeps the
    music under the game -- anything else that moved the faders (a song change) is pulled back."""
    if _r["phase"] not in ("go", "playing"):
        return
    if state.simon_phase in ("playback", "input", "fail"):
        _r["phase"] = "playing"
    from drivers import midi_driver
    if midi_driver._fader_tween is None and midi_driver._current_fader_pct > _duck_target() + 1.0:
        midi_driver.tween_channel_faders_to(_duck_target(), 0.6)


def close_early():
    """Simon closed by something other than NEW PLAYER? (2026-12-14): the round still ends -- games
    already played keep their points -- and the show moves on, with the music back up."""
    from drivers import midi_driver
    if not _r["phase"]:
        return
    _leds(False)
    midi_driver.tween_channel_faders_to(float(state.music_volume), 1.0)
    print(f"[SIMON ROUND] Simon closed early -- ending the round ({len(_r['games'])} game(s) count).")
    _finish()


def abort():
    """The show stopped / the host cancelled: close Simon and give the music back (no points)."""
    from drivers import midi_driver, simon_engine
    if not _r["phase"]:
        return
    _leds(False)
    _r.update(phase="", games=[], pid="")
    _set_stage("", time.time())
    if state.mode == state.MODE_SIMON:
        simon_engine.exit_simon()
    midi_driver.tween_channel_faders_to(float(state.music_volume), 1.0)
    print("[SIMON ROUND] Stopped.")


def view():
    """Phones / admin: where the game is."""
    if not _r["phase"]:
        return None
    post = _r["phase"] in _POST
    rounds = state.simon_final_rounds if post else (max(0, state.simon_round - 1) if _r["phase"] == "playing" else 0)
    cur_pid = _r["games"][-1]["pid"] if post and _r["games"] else _r["pid"]
    best = _best(_r["games"])
    return {"stage": _r["phase"], "rounds": rounds, "points": _points(rounds),
            "team": _name(cur_pid) or "1 UP", "player_id": cur_pid, "game": len(_r["games"]) + (0 if post else 1),
            "best_team": (_name(best["pid"]) or "1 UP") if best else "", "best_points": best["points"] if best else 0,
            "dethroned": state.simon_dethroned_team if _r["phase"] in ("dethroned", "tally") else "",
            "games": [{"team": _name(g["pid"]) or "1 UP", "rounds": g["rounds"], "points": g["points"]}
                      for g in _r["games"]],
            "ask_left": max(0, round(config.SIMON_NEW_PLAYER_WAIT_SECONDS - (time.time() - state.simon_stage_at)))
            if _r["phase"] == "newplayer" else 0}
