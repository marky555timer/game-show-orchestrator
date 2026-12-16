"""drivers/solo_challenge.py
Solo challenges (2026-11-20, docs/rounds_design.md build step 4).

One player takes over the device for their team. ALL OR NOTHING: win = +stakes to the team's
NIGHT score, lose = -stakes (the night score never goes below 0). Stakes: SOLO_STAKES, except
Cliffhanger, which plays for enough to win the night (stakes_for(), 2026-11-29). The host picks the team and
the challenge on the admin page (Rounds card -> Solo challenge) and starts it; phones show
"<Team> is taking the challenge!" and then the result.

A challenge can be launched any time the show is live and idle (DJ mode, no question / medley /
price game up), including during an intermission. When the running ROUND is a `solo_challenge`
round (drivers/round_engine.py), the result also ends that round (straight to the intermission, or
the outro after the last round).

Challenges are a registry (CHALLENGES) so Cliffhanger (step 5) and Space Invaders (later) are one
entry each. Simon: the existing hardware Simon game (drivers/simon_engine.py); clearing
config.SOLO_SIMON_WIN_ROUNDS rounds wins, a miss or timing out loses.

The stakes go into state.show_cumulative_scores (the night tally), not the round score, so they can
never trigger a trivia round's goal.
"""
import time

import config
from state import state

CHALLENGES = {
    "simon": {"name": "Tipsy Simon", "available": True,
              "rule": f"clear {config.SOLO_SIMON_WIN_ROUNDS} rounds"},
    "cliffhanger": {"name": "Cliffhanger", "available": True,
                    "rule": f"guess the year of {config.CLIFF_SONGS} songs -- over {config.CLIFF_SPACES} years off in total and he falls"},
}

# phase: "" (idle) | "playing" | "result"
_s = {"phase": "", "challenge": "", "player_id": "", "team": "", "result": "", "delta": 0,
      "started_at": 0.0, "result_until": 0.0, "won": False, "detail": "", "stakes": config.SOLO_STAKES,
      "points_round": False, "points": 0, "rounds": 0}


def _simon_points_round():
    """A Tipsy Simon ROUND (drivers/simon_round.py) is being played: points per round cleared
    instead of all or nothing, and the host only says which team is playing."""
    return _s["phase"] in ("playing", "result") and _is_simon_round()


def _is_simon_round():
    """The challenge on is a Tipsy Simon ROUND -- the flag alone isn't trusted (2026-12-15)."""
    return bool(_s.get("points_round")) and _s["challenge"] == "simon"


def _only_team():
    teams = [pid for pid, p in state.quiz_players.items() if not p.get("idle")]
    return teams[0] if len(teams) == 1 else ""


def only_team():
    return _only_team()


def team_name(pid):
    return _team_name(pid)


def start_simon_round():
    """drivers/simon_round.py::begin: the round's game starts on its own; the team is the only team
    playing, or whichever the host picks (START on the admin card) any time before the score."""
    if active():
        return False
    pid = _only_team()
    team = _team_name(pid) if pid else ""
    _s.update(phase="playing", challenge="simon", player_id=pid, team=team, result="", delta=0,
              started_at=time.time(), result_until=0.0, won=False, detail="", stakes=0,
              points_round=True, points=0, rounds=0)
    print(f"[SOLO] Tipsy Simon round: {'playing for ' + team if team else 'waiting for the host to say which team is playing'}.")
    return True


def simon_round_finished(credits, best):
    """drivers/simon_round.py: NEW PLAYER? -> NO. `credits` = {pid: best game points}; each team gets its
    best game on its night score, and the round ends (to the intermission / the show's end)."""
    if not _simon_points_round() or _s["phase"] != "playing":
        return
    deltas = {pid: apply_stakes(pid, pts) for pid, pts in credits.items() if pts > 0 and pid in state.quiz_players}
    pid = (best or {}).get("pid") or ""
    team = _team_name(pid) if pid else "1 UP"
    points, rounds = int((best or {}).get("points", 0)), int((best or {}).get("rounds", 0))
    _s.update(phase="result", won=points > 0, delta=deltas.get(pid, 0), points=points, rounds=rounds,
              player_id=pid, team=team, detail=f"{rounds} round{'' if rounds == 1 else 's'}",
              result="win" if points > 0 else "lose", result_until=time.time() + config.SOLO_RESULT_SECONDS)
    for p, d in deltas.items():
        print(f"[SOLO] Tipsy Simon round: {_team_name(p)} +{d} night points (best game).")
    if not credits:
        print("[SOLO] Tipsy Simon round over -- no team was picked, no points added.")
    from drivers import round_engine
    if state.round_type == "solo_challenge":
        round_engine.end_solo_round(team, points > 0, _s["delta"], "simon")


def night_score(pid):
    p = state.quiz_players.get(pid) or {}
    return int(state.show_cumulative_scores.get(pid, 0)) + int(p.get("score", 0))


def stakes_for(challenge, player_id):
    """What the challenge is played for. Cliffhanger (2026-11-29): enough to win the night -- the gap to
    the best other team's night score plus one, rounded up to config.CLIFF_STAKES_ROUND_TO, at least
    config.CLIFF_STAKES_MIN; a loss takes the same off (down to zero). Others: config.SOLO_STAKES."""
    if challenge != "cliffhanger":
        return config.SOLO_STAKES
    best_other = max((night_score(pid) for pid in state.quiz_players if pid != player_id), default=0)
    gap = best_other - night_score(player_id) + 1
    step = max(1, int(config.CLIFF_STAKES_ROUND_TO))
    return min(int(config.CLIFF_STAKES_MAX), max(int(config.CLIFF_STAKES_MIN), -(-gap // step) * step))


def active():
    """A challenge is being played (its result screen counts too)."""
    return _s["phase"] in ("playing", "result")


def playing():
    return _s["phase"] == "playing"


def _team_name(pid):
    p = state.quiz_players.get(pid) or {}
    return p.get("name") or p.get("initials") or "???"


def _idle_reason():
    if state.show_phase != "live":
        return "No show is live."
    if active():
        return "A challenge is already running."
    if state.win_sequence_active:
        return "A round is ending -- wait for the intermission."
    if state.mode != state.MODE_DJ:
        return "Something is on screen (a question or a game) -- wait for it to finish."
    if state.medley_active or state.price_game_active or state.mystery_active:
        return "A medley / price game / question is running -- wait for it to finish."
    return None


def start(challenge, player_id):
    """Admin START CHALLENGE. Returns (ok, message)."""
    spec = CHALLENGES.get(challenge)
    if not spec or not spec["available"]:
        return False, f"{(spec or {}).get('name', challenge)} isn't available yet."
    if player_id not in state.quiz_players:
        return False, "Pick a team that is playing tonight."
    if _simon_points_round() and challenge == "simon":
        if _s["phase"] != "playing":
            return False, "The Simon round is already over."
        from drivers import simon_round
        msg = simon_round.set_team(player_id)
        return (True, msg) if msg else (False, "Simon isn't running.")
    why = _idle_reason()
    if why:
        return False, why
    team = _team_name(player_id)
    stakes = stakes_for(challenge, player_id)
    # points_round etc. reset too (2026-12-15): a Cliffhanger started after a Tipsy Simon round kept the
    # Simon round's flag -- the remote forced the Simon panel up over the Cliffhanger controls and phones
    # showed the Simon game.
    _s.update(phase="playing", challenge=challenge, player_id=player_id, team=team, result="", delta=0,
              started_at=time.time(), result_until=0.0, won=False, detail="", stakes=stakes,
              points_round=False, points=0, rounds=0)
    print(f"[SOLO] {team} takes the {spec['name']} challenge for +/-{stakes} (night score {night_score(player_id)}).")
    if challenge == "simon":
        from drivers import simon_engine
        state.trivia_confirm_active = False
        simon_engine.enter_simon_hardware()
    elif challenge == "cliffhanger":
        from drivers import cliffhanger_engine
        ok, why = cliffhanger_engine.start()
        if not ok:
            _s["phase"] = ""
            return False, why
    state.set_message(f"{team.upper()} TAKES THE CHALLENGE!", 3.0)
    return True, f"{team} is playing {spec['name']} for {stakes} points."


def cancel(end_round=False):
    """Admin CANCEL: stop the challenge with no points either way. end_round (the host's buttons,
    2026-12-14): a Tipsy Simon ROUND then ends too and the show goes on to the intermission."""
    if not playing():
        return False
    print(f"[SOLO] {_s['team']}'s challenge cancelled by the host -- no points change.")
    simon_round_cancelled = bool(_is_simon_round())
    _s["phase"] = ""
    if _is_simon_round():
        from drivers import simon_round
        simon_round.abort()
    if _s["challenge"] == "simon" and state.mode == state.MODE_SIMON:
        from drivers import simon_engine
        simon_engine.exit_simon()
    if _s["challenge"] == "cliffhanger":
        from drivers import cliffhanger_engine
        cliffhanger_engine.cancel()
    state.set_message("CHALLENGE CANCELLED", 2.0)
    if end_round and simon_round_cancelled and state.round_type == "solo_challenge":
        from drivers import round_engine
        print("[SOLO] Tipsy Simon round ended by the host -- on with the show.")
        round_engine.end_solo_round("", False, 0, "simon")
    return True


def apply_stakes(player_id, delta):
    """Adds `delta` to the team's NIGHT score (cumulative + round), never below 0. Returns the change
    actually applied."""
    player = state.quiz_players.get(player_id) or {}
    round_pts = int(player.get("score", 0))
    cum = int(state.show_cumulative_scores.get(player_id, 0))
    new_cum = max(-round_pts, cum + int(delta))
    state.show_cumulative_scores[player_id] = new_cum
    return new_cum - cum


def _finish(won, detail=""):
    if not playing():
        return
    delta = apply_stakes(_s["player_id"], _s["stakes"] if won else -_s["stakes"])
    _s.update(phase="result", won=won, delta=delta, detail=detail, result="win" if won else "lose",
              result_until=time.time() + config.SOLO_RESULT_SECONDS)
    team = _s["team"]
    print(f"[SOLO] {team} {'WON' if won else 'lost'} {_s['challenge']} ({detail}) -- night score {delta:+d}.")
    if won:
        try:
            from audio.audio_engine import load_sound, play_processed_sound
            play_processed_sound(load_sound(config.resource_path("audio", "sound_effects", "bigWin.wav")), volume=1.0)
        except Exception as e:
            print(f"[SOLO] bigWin.wav failed: {e}")
        state.set_message(f"{team.upper()} WINS {_s['stakes']}!", config.SOLO_RESULT_SECONDS)
    else:
        state.set_message(f"{team.upper()} LOSES {abs(delta)}", config.SOLO_RESULT_SECONDS)
    from drivers import round_engine
    if _s["challenge"] == "cliffhanger":
        # 2026-12-12: a dramatic score tally (LEDs + phones), music back up, THEN the round ends.
        now = time.time()
        state.cliff_tally_at, state.cliff_tally_points, state.cliff_tally_team = now, int(delta), team
        _s["result_until"] = now + config.CLIFF_TALLY_SECONDS + 1.0
        _s["end_round_at"] = now + config.CLIFF_TALLY_SECONDS if state.round_type == "solo_challenge" else 0.0
        try:
            from drivers import midi_driver
            midi_driver.tween_channel_faders_to(state.music_volume, 2.0)
        except Exception as e:
            print(f"[SOLO] music back up failed: {e}")
        return
    if state.round_type == "solo_challenge":
        round_engine.end_solo_round(team, won, delta, _s["challenge"])


def finish_external(won, detail=""):
    """A challenge engine that decides its own result (drivers/cliffhanger_engine.py)."""
    _finish(won, detail)


def holds_song():
    """The challenge keeps the song where it is (no auto-DJ moves): Cliffhanger's listening / climbing."""
    if not playing() or _s["challenge"] != "cliffhanger":
        return False
    from drivers import cliffhanger_engine
    return cliffhanger_engine.holds_song()


def simon_round_cleared(rounds_cleared):
    """drivers/simon_engine.py::press(), every cleared Simon round. True = the challenge is won and
    Simon has been closed (the caller must stop)."""
    if not playing() or _s["challenge"] != "simon":
        return False
    if rounds_cleared < config.SOLO_SIMON_WIN_ROUNDS:
        return False
    from drivers import simon_engine
    simon_engine.exit_simon()
    _finish(True, f"cleared {rounds_cleared} rounds")
    return True


def update(now):
    """Per frame (drivers/show_engine.py::update)."""
    if _s["phase"] == "playing":
        if state.show_phase != "live":
            _s["phase"] = ""      # show stopped / new game: drop it, no points
            if _is_simon_round():
                from drivers import simon_round
                simon_round.abort()
            if _s["challenge"] == "cliffhanger":
                from drivers import cliffhanger_engine
                cliffhanger_engine.cancel()
            return
        if _s["challenge"] == "cliffhanger":
            from drivers import cliffhanger_engine
            cliffhanger_engine.update(now)
            return
        if _is_simon_round():
            from drivers import simon_round
            simon_round.tick(now)
            if state.mode != state.MODE_SIMON and now - _s["started_at"] > 2.0:
                print("[SOLO] Tipsy Simon round: Simon closed early -- the round ends, on with the show.")
                simon_round.close_early()     # games played keep their points; the round ends
                if _s["phase"] == "playing":
                    _s["phase"] = ""
                    from drivers import round_engine
                    if state.round_type == "solo_challenge":
                        round_engine.end_solo_round("1 UP", False, 0, "simon")
            return
        if _s["challenge"] == "simon" and state.mode != state.MODE_SIMON and now - _s["started_at"] > 1.0:
            # Simon went back to DJ mode on its own: a miss (after its score review) or a timeout.
            _finish(False, f"cleared {max(0, state.simon_round - 1)} of {config.SOLO_SIMON_WIN_ROUNDS} rounds")
    elif _s["phase"] == "result" and _s.get("end_round_at") and now >= _s["end_round_at"]:
        _s["end_round_at"] = 0.0
        state.cliff_tally_at = 0.0
        if state.show_phase == "live":
            from drivers import round_engine
            round_engine.end_solo_round(_s["team"], _s["won"], _s["delta"], _s["challenge"])
    elif _s["phase"] == "result" and now >= _s["result_until"]:
        _s["phase"] = ""
        _s["points_round"] = False
        state.cliff_tally_at = 0.0
        if _s["challenge"] == "cliffhanger":
            from drivers import cliffhanger_engine
            cliffhanger_engine.clear()


def public_view():
    """Phones (web/remote_server.py player state): None when nothing is happening."""
    if not active():
        return None
    spec = CHALLENGES.get(_s["challenge"]) or {}
    if _is_simon_round():
        from drivers import simon_round
        g = simon_round.view() or {}
        res = _s["phase"] == "result"
        rounds = _s["rounds"] if res else g.get("rounds", 0)
        points = _s["points"] if res else g.get("points", 0)
        return {"phase": _s["phase"], "kind": "points", "challenge": "Tipsy Simon",
                "team": _s["team"] if res else g.get("team", "1 UP"),
                "player_id": _s["player_id"] if res else g.get("player_id", ""),
                "stage": g.get("stage", "final" if res else ""), "game": g.get("game", 1),
                "best_team": g.get("best_team", ""), "best_points": g.get("best_points", 0),
                "dethroned": g.get("dethroned", ""), "games": g.get("games", []), "ask_left": g.get("ask_left", 0),
                "rounds": rounds, "points": points, "per_round": config.SIMON_ROUND_POINTS,
                "double_after": 10 ** 6, "delta": _s["delta"],
                "result": _s["result"], "detail": _s["detail"], "round": rounds, "stakes": 0, "progress": "",
                "rule": f"{config.SIMON_ROUND_POINTS} points a round"}
    return {"phase": _s["phase"], "challenge": spec.get("name", _s["challenge"]), "rule": spec.get("rule", ""),
            "team": _s["team"], "player_id": _s["player_id"], "stakes": _s["stakes"],
            "result": _s["result"], "delta": _s["delta"], "detail": _s["detail"],
            "tally": _s["challenge"] == "cliffhanger" and _s["phase"] == "result",
            "round": max(0, state.simon_round - 1) if _s["challenge"] == "simon" and _s["phase"] == "playing" else None,
            "progress": _progress()}


def _progress():
    if _s["challenge"] == "cliffhanger":
        from drivers import cliffhanger_engine
        return cliffhanger_engine.progress_text()
    return ""


def status():
    """Admin page."""
    teams = sorted(({"player_id": pid, "name": _team_name(pid),
                     "night": state.show_cumulative_scores.get(pid, 0) + p.get("score", 0),
                     "cliff_stakes": stakes_for("cliffhanger", pid)}
                    for pid, p in state.quiz_players.items() if not p.get("idle")), key=lambda t: t["name"].lower())
    from drivers import cliffhanger_engine
    simon_pick = bool(_simon_points_round() and _s["phase"] == "playing")
    return {"ok": True, "view": public_view(), "can_start": _idle_reason() is None or simon_pick,
            "why_not": _idle_reason(), "simon_round": bool(_is_simon_round() and active()),
            "cliff": cliffhanger_engine.admin_view() if _s["challenge"] == "cliffhanger" else None,
            "pregame": cliffhanger_engine.pregame_view(),
            "round_game": state.round_solo_game if state.round_type == "solo_challenge" else "",
            "stakes": config.SOLO_STAKES, "teams": teams, "solo_round": state.round_type == "solo_challenge",
            "challenges": [{"key": k, "name": v["name"], "available": v["available"], "rule": v["rule"]}
                           for k, v in CHALLENGES.items()]}
