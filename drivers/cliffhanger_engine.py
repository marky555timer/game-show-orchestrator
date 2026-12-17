"""drivers/cliffhanger_engine.py
Cliffhanger solo challenge (2026-11-20, docs/rounds_design.md build step 5). Price-Is-Right style.

Three songs. For each one the player hears the song and guesses its YEAR; the host types the guess on
the admin page (the song's year is pre-filled from track_cache.json and can be corrected). The climber
moves up one space per year off, cumulative across the songs; there are config.CLIFF_SPACES (25)
spaces. More than 25 in total = he falls off the cliff (lose); 25 or fewer after the last (5th) song = win.
Songs change with a plain crossfade (no sweeper / announcement), and the next song starts on its own
config.CLIFF_NEXT_SONG_SECONDS after a climb. The host types guesses on /cliff (web/static/cliff.html).
Stakes are drivers/solo_challenge.py's (+/-1500 on the night score).

The climb takes config.CLIFF_SECONDS_PER_SPACE per space, with gameMusic/cliffhanger.wav playing while
he moves; a fall plays sound_effects/wilhelm.wav, a win sound_effects/bigWin.wav (solo_challenge).
The song under the challenge is held (no auto-DJ moves). Since 2026-11-29 the game starts in SILENCE:
each song is cued silently and waits for START SONG on /cliff, plays config.CLIFF_PLAY_SECONDS from its
chorus, then is cut off dead (CUT SONG cuts it sooner); the player answers in silence. NEXT SONG on the
admin page cues the next one.

Cliffhanger ROUNDS (2026-11-22, the designer's "Cliffhanger (solo)" round type) open on a PREGAME
(pregame_*): the LED panels show only "Cliffhanger!" on panels 1+2 with the marquee's movie chase
around them (the TV board draws the same), and the host's /cliff page becomes the pregame control
panel -- FADE MUSIC (to 1/4 of the volume) / RAISE VOLUME (back), the team (lowest night score first,
preselected) and BEGIN GAME. BEGIN GAME raises the volume, starts the challenge (the first quiz song
plays at once), wipes "What year did this song debut?" across all six panels and turns /cliff into the
guess screen. The TV holds the board for config.CLIFF_TV_BOARD_SECONDS, then fades to the mountain.

Displays: the TV board (graphics/rig_view.py, practice rig) shows the animated mountain art from
view(); the LED panels show song / guess / year / spaces (graphics/matrix_canvas.py); the marquee
chases while he climbs and on a win and goes dark on a fall (drivers/wled_engine.py).
"""
import json
import random
import time

import config
from state import state

# phase: "" | "listen" (song playing, waiting for the guess) | "climb" | "between" (waiting for NEXT
# SONG) | "fall" | "result"
_c = {"phase": ""}
_auto = {"on": None}     # AUTO HOST (2026-11-23); None = not read from disk yet


def active():
    return bool(_c.get("phase"))


def _years():
    """track_key -> release year, from the trivia cache (the AI's release_year on each question)."""
    try:
        with open(config.TRACK_CACHE_PATH, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except Exception as e:
        print(f"[CLIFFHANGER] Could not read {config.TRACK_CACHE_PATH}: {e}")
        return {}
    out = {}
    for key, questions in cache.items():
        for q in questions if isinstance(questions, list) else []:
            try:
                y = int(q.get("release_year") or 0)
            except (TypeError, ValueError, AttributeError):
                y = 0
            if 1900 <= y <= 2100:
                out[key] = y
                break
    return out


def _pick_song():
    """The next song with a known year. 2026-11-24 (operator): from the running show's PLAYLIST first
    (its next songs, in order -- so the Show Designer can show which ones Cliffhanger will use), then a
    random library song from the show's decades; never the one playing, never one already used."""
    from drivers.music_library import music_library
    from drivers.factoid_engine import _sanitize_track_key
    from drivers import show_runner
    years = _c.get("years") or {}
    used = _c.get("used", set())

    # 2026-12-17 (operator): a show that is mostly NOT country never asks a country song here
    # (Country Night still does). No show to judge by: no country either.
    share = show_runner.genre_share("Country")
    no_country = share is None or share < 0.5

    def ok(t):
        if no_country and show_runner.track_genre(t) == "Country":
            return False
        return t["path"] not in used and t["path"] != state.now_playing_path

    def year_of(t):
        return years.get(_sanitize_track_key(t.get("title", ""), t.get("artist", "")))

    decades = set(show_runner.show_decades())
    for t in show_runner.upcoming_tracks():
        if ok(t) and year_of(t) and (not decades or show_runner.track_decade(t) in decades):
            return t, year_of(t)
    pool = [(t, year_of(t)) for t in music_library.all_tracks() if ok(t) and year_of(t)]
    if decades:
        pool = [(t, y) for t, y in pool if show_runner.track_decade(t) in decades] or pool
    if not pool:
        return None
    try:
        from drivers import deck_orchestrator
        allowed = {t["path"] for t in deck_orchestrator._apply_show_filters([t for t, _ in pool])}
        pool = [(t, y) for t, y in pool if t["path"] in allowed] or pool
    except Exception:
        pass
    return random.choice(pool)


def _deck():
    return "deck1" if state.active_deck == 1 else "deck2"


def _chorus_start(track):
    """Seconds into the song where its chorus starts: the saved (hand-approved) medley clip, else the
    analysed best hook, else config.CLIFF_CHORUS_FALLBACK_FRACTION of the way through."""
    import os
    name = os.path.basename(track["path"])
    dur = float(track.get("duration") or 0.0)
    start = None
    try:
        from drivers import track_record
        clip = track_record.clips().get(name)
        if clip and clip.get("in") is not None:
            start, src = float(clip["in"]), "saved clip"
    except Exception:
        pass
    if start is None:
        try:
            from drivers import medley_engine
            a = medley_engine._load(medley_engine._analysis, config.MEDLEY_ANALYSIS_FILE).get(name) or {}
            if a.get("hooks"):
                start, src = float(a["hooks"][0]["start"]), "analysed hook"
            dur = dur or float(a.get("duration") or 0.0)
        except Exception:
            pass
    if start is not None and dur and not (0.0 < start < dur - config.CLIFF_CHORUS_MIN_LEFT_SECONDS):
        start = None
    if start is None:
        start, src = dur * config.CLIFF_CHORUS_FALLBACK_FRACTION, f"{config.CLIFF_CHORUS_FALLBACK_FRACTION:.0%} (no chorus found)"
    print(f"[CLIFFHANGER] Starts at {start:.1f}s ({src}).")
    return start


# Each song (2026-11-29, operator): it waits in SILENCE until the host presses START SONG (/cliff),
# plays from its chorus for config.CLIFF_PLAY_SECONDS and is cut off abruptly -- or sooner with CUT
# SONG -- and the player answers in silence.
#   _c["play"]: "ready" (cued, silent) | "loading" (START pressed, the deck move is on its way) |
#               "cut_pending" (cut/guessed before it got going: cut the moment it lands) |
#               "playing" | "done" (cut)


def _cue(track):
    """Cue the song (decoded ahead in the background) without playing it."""
    from drivers import deck_orchestrator
    deck_orchestrator.set_cued_track(track["path"])
    deck_orchestrator.set_start_offset(track["path"], _chorus_start(track))


def _silence(seconds):
    from drivers import deck_orchestrator
    try:
        deck_orchestrator.dj_engine.ramp_volume(_deck(), 0.0, seconds)
    except Exception as e:
        print(f"[CLIFFHANGER] Silencing the deck failed: {e}")


def _load_song(index):
    if _c.get("play") in ("loading", "cut_pending"):
        return False                     # a song is on its way to the deck -- let it land first
    got = _pick_song()
    if got is None:
        return False
    track, year = got
    was_playing = _c.get("play") == "playing"
    _c["used"].add(track["path"])
    _c.update(song=index, title=track.get("title", ""), artist=track.get("artist", ""), path=track["path"],
              year=year, guess=None, off=None, phase="listen", listen_at=time.time(),
              play="ready", play_at=0.0, cut_at=0.0, auto_guessed=False)
    _silence(config.CLIFF_CUT_SECONDS if was_playing else config.CLIFF_SILENCE_FADE_SECONDS)
    _cue(track)
    print(f"[CLIFFHANGER] Song {index + 1}/{config.CLIFF_SONGS}: {track.get('artist')} - {track.get('title')} "
          f"({year}) -- cued, silent until START SONG.")
    return True


def start_song():
    """/cliff START SONG: the cued song starts at once (from its chorus). Returns (ok, message)."""
    if _c.get("phase") != "listen" or _c.get("play") != "ready":
        return False, "No song waiting to start."
    from drivers import deck_orchestrator, auto_dj_engine
    deck_orchestrator.set_cued_track(_c["path"])      # still first in line (nothing else moves during the game)
    deck_orchestrator.trigger_plain_move(fade=config.CLIFF_START_FADE_SECONDS)
    auto_dj_engine.notify_manual_track_move()
    _c.update(play="loading", play_req=time.time())
    print("[CLIFFHANGER] START SONG.")
    return True, ""


def cut_song(why="host"):
    """/cliff CUT SONG (or the CLIFF_PLAY_SECONDS limit): stop the song dead. Returns (ok, message)."""
    play = _c.get("play")
    if play == "loading":
        _c["play"] = "cut_pending"
        return True, ""
    if play != "playing":
        return False, "No song playing."
    _silence(config.CLIFF_CUT_SECONDS)
    _c.update(play="done", cut_at=time.time())
    print(f"[CLIFFHANGER] Song cut ({why}) after {time.time() - _c.get('play_at', time.time()):.1f}s.")
    return True, ""


def _play_tick(now):
    play = _c.get("play")
    if play in ("loading", "cut_pending"):
        if state.now_playing_path == _c.get("path"):
            _c["play_at"] = now
            if play == "cut_pending":
                _c["play"] = "playing"
                cut_song("cut before it started")
            else:
                _c["play"] = "playing"
        elif now - _c.get("play_req", now) > config.CLIFF_START_TIMEOUT_SECONDS:
            print("[CLIFFHANGER] The song never started -- START SONG is back.")
            _c["play"] = "ready" if play == "loading" else "done"
    elif play == "playing" and now - _c.get("play_at", now) >= config.CLIFF_PLAY_SECONDS:
        cut_song(f"{config.CLIFF_PLAY_SECONDS:.0f} s up")


def start():
    """drivers/solo_challenge.py::start. Returns (ok, message)."""
    q_t0 = time.time() if _pre.get("beginning") else 0.0
    _c.clear()
    _c.update(phase="", years=_years(), used=set(), total=0, shown=0.0, climb_from=0.0, climb_to=0.0,
              t0=0.0, fall_at=0.0, result="", history=[], q_t0=q_t0)
    if not _load_song(0):
        _c["phase"] = ""
        return False, "No songs with a known year in the library -- Cliffhanger needs tagged songs."
    return True, ""


def reroll():
    """Admin "different song": before the guess, swap this song for another."""
    if _c.get("phase") != "listen":
        return False
    return _load_song(_c["song"])


def guess(year, actual=None):
    """Admin SUBMIT GUESS. `actual` corrects the song's year. Returns (ok, message)."""
    if _c.get("phase") != "listen":
        return False, "Not waiting for a guess."
    try:
        year = int(year)
        actual = int(actual) if actual not in (None, "") else int(_c["year"])
    except (TypeError, ValueError):
        return False, "Enter the guess as a year, e.g. 1984."
    if not (1900 <= year <= 2100):
        return False, "That doesn't look like a year."
    _c["year"] = actual
    off = abs(year - actual)
    now = time.time()
    _c.update(guess=year, off=off)
    _c["history"].append({"song": _c["song"] + 1, "title": _c["title"], "artist": _c["artist"],
                          "guess": year, "year": actual, "off": off})
    start_at = float(_c["total"])
    _c["total"] += off
    # Over the limit: he climbs to the very edge, then over it.
    target = float(min(_c["total"], config.CLIFF_SPACES + config.CLIFF_OVERHANG_SPACES))
    print(f"[CLIFFHANGER] Guess {year}, actual {actual}: {off} off -- total {_c['total']}/{config.CLIFF_SPACES}.")
    if _c.get("play") == "loading":
        _c["play"] = "cut_pending"       # guessed before it got going: it's cut the moment it lands
    elif _c.get("play") == "playing":
        cut_song("guess is in")
    if target > start_at:
        # Wrong: the buzzer first, then the climb music and the slide (update() starts them).
        _sfx("buzzer.wav")
        _c.update(phase="buzz", climb_from=start_at, climb_to=target, buzz_until=now + config.CLIFF_BUZZ_SECONDS)
    else:
        if off == 0 and _c["song"] + 1 < config.CLIFF_SONGS:
            _sfx("bigWin.wav")      # spot on (the last song's win plays it from solo_challenge)
        _after_climb(now)
    return True, f"{off} year{'s' if off != 1 else ''} off."


def _sfx(name):
    try:
        from audio.audio_engine import load_sound, play_processed_sound
        play_processed_sound(load_sound(config.resource_path("audio", "sound_effects", name)), volume=1.0)
    except Exception as e:
        print(f"[CLIFFHANGER] {name} failed: {e}")


def _after_climb(now):
    _c["shown"] = _c["climb_to"] if _c["phase"] == "climb" else _c["shown"]
    if _c["total"] > config.CLIFF_SPACES:
        _c.update(phase="fall", fall_at=now)
        try:
            from audio.audio_engine import load_sound, play_processed_sound
            play_processed_sound(load_sound(config.resource_path("audio", "sound_effects", "wilhelm.wav")), volume=1.0)
        except Exception as e:
            print(f"[CLIFFHANGER] wilhelm.wav failed: {e}")
        print("[CLIFFHANGER] Over the edge -- he falls!")
    elif _c["song"] + 1 >= config.CLIFF_SONGS:
        _finish(True)
    else:
        _c.update(phase="between", next_at=now + config.CLIFF_NEXT_SONG_SECONDS)


def next_song():
    """Admin NEXT SONG after a guess."""
    if _c.get("phase") != "between":
        return False, "Not between songs."
    if not _load_song(_c["song"] + 1):
        return False, "No more songs with a known year."
    return True, ""


def _restore_audio():
    from audio.audio_engine import fade_out_game_music
    from drivers import deck_orchestrator
    fade_out_game_music(800)
    try:
        deck_orchestrator.dj_engine.ramp_volume(_deck(), 1.0, 1.5)
    except Exception:
        pass


def _finish(won):
    _c.update(phase="result", result="win" if won else "lose")
    _restore_audio()
    from drivers import solo_challenge
    solo_challenge.finish_external(won, f"{_c['total']} year{'s' if _c['total'] != 1 else ''} off in total")


def cancel():
    if active():
        _c["phase"] = ""
        _restore_audio()
    _pre["done_round"] = None     # a cancelled Cliffhanger round's pregame comes back up


def clear():
    """solo_challenge: the result screen is over."""
    _c["phase"] = ""


def update(now):
    _play_tick(now)
    ph = _c.get("phase")
    if ph == "buzz" and now >= _c.get("buzz_until", 0):
        from audio.audio_engine import play_random_game_music
        play_random_game_music(config.CLIFF_CLIMB_SOUND, loop=True)   # covers a long climb
        _c.update(phase="climb", t0=now)
    elif ph == "climb":
        dur = (_c["climb_to"] - _c["climb_from"]) * config.CLIFF_SECONDS_PER_SPACE
        if now - _c["t0"] >= dur:
            from audio.audio_engine import fade_out_game_music
            fade_out_game_music(600)
            _after_climb(now)
    elif ph == "fall" and now - _c["fall_at"] >= config.CLIFF_FALL_SECONDS:
        _finish(False)
    elif ph == "between" and _c.get("next_at") and now >= _c["next_at"]:
        _c["next_at"] = 0.0
        ok, why = next_song()            # the simple host page has no NEXT SONG button
        if not ok:
            print(f"[CLIFFHANGER] Auto next song failed: {why}")


def holds_song():
    return _c.get("phase") in ("listen", "buzz", "climb", "between", "fall")


def view():
    """The TV board / LED panels (None when not running)."""
    if not active():
        return None
    return {"phase": _c["phase"], "song": _c.get("song", 0) + 1, "songs": config.CLIFF_SONGS,
            "guess": _c.get("guess"), "year": _c.get("year") if _c.get("guess") is not None else None,
            "off": _c.get("off"), "total": _c.get("total", 0), "spaces": config.CLIFF_SPACES,
            "from": _c.get("climb_from", 0.0), "to": _c.get("climb_to", 0.0), "t0": _c.get("t0", 0.0),
            "shown": _c.get("shown", 0.0), "sps": config.CLIFF_SECONDS_PER_SPACE,
            "fall_at": _c.get("fall_at", 0.0), "result": _c.get("result", ""),
            # BEGIN GAME from the pregame: when the "What year did this song debut?" wipe started
            "q_t0": _c.get("q_t0", 0.0), "q_led": config.CLIFF_QUESTION_LED_SECONDS,
            "q_tv": config.CLIFF_TV_BOARD_SECONDS, "q_fade": config.CLIFF_TV_FADE_SECONDS,
            # the song is revealed with its year, once the guess is in
            "title": _c.get("title", "") if _c.get("guess") is not None else "",
            "artist": _c.get("artist", "") if _c.get("guess") is not None else ""}


def host_view():
    """/cliff, the simple host page: the song's title and artist (for the host only). Its year only once
    the guess is in ("answer", 2026-12-01) -- kept up through the wait for the next START SONG."""
    if not active():
        return None
    play = _c.get("play", "")
    left = (max(0.0, config.CLIFF_PLAY_SECONDS - (time.time() - _c.get("play_at", 0.0)))
            if play == "playing" else None)
    answer = None
    if _c.get("history") and (_c["phase"] != "listen" or play == "ready"):
        h = _c["history"][-1]
        answer = {"song": h["song"], "title": h["title"], "guess": h["guess"], "year": h["year"], "off": h["off"]}
    return {"phase": _c["phase"], "song": _c.get("song", 0) + 1, "songs": config.CLIFF_SONGS,
            "total": _c.get("total", 0), "spaces": config.CLIFF_SPACES, "result": _c.get("result", ""),
            "title": _c.get("title", ""), "artist": _c.get("artist", ""),
            # START SONG / CUT SONG (2026-11-29): which button the page shows, and the seconds left
            "play": play, "play_left": left, "answer": answer}


def admin_view():
    if not active():
        return None
    return {**view(), "title": _c.get("title", ""), "artist": _c.get("artist", ""),
            "song_year": _c.get("year"), "history": _c.get("history", [])}


def progress_text():
    if not active():
        return ""
    t = f"Song {_c.get('song', 0) + 1} of {config.CLIFF_SONGS} · {_c.get('total', 0)}/{config.CLIFF_SPACES} spaces"
    if _c.get("guess") is not None:
        t += f" · guessed {_c['guess']}, it was {_c['year']} ({_c['off']} off)"
    return t


def light_mode():
    """The DMX up lights and the outline strip during the challenge (2026-12-17, operator): no light
    show while no song is playing -- "dark" -- and it comes back (None = the normal show) the moment a
    quiz song starts; the climb (the climber moving up the hill) is solid "yellow". The result screen
    (the song is back up) and the pregame run the normal show."""
    ph = _c.get("phase")
    if not ph or ph == "result":
        return None
    if ph == "climb":
        return "yellow"
    if ph == "listen" and _c.get("play") == "playing":
        return None
    return "dark"


def marquee_mode():
    ph = _c.get("phase")
    if ph == "climb" or (ph == "result" and _c.get("result") == "win"):
        return "chase"
    if ph == "fall" or (ph == "result" and _c.get("result") == "lose"):
        return "dark"
    return ""


# ------------------------------------------------------------------ pregame (Cliffhanger rounds)
# on: the title + chase are up and /cliff is the pregame panel. round: state.round_index it belongs to.
# vol_before: the volume FADE MUSIC came down from (None = not faded).
_pre = {"on": False, "round": None, "started": 0.0, "vol_before": None, "beginning": False, "done_round": None}


def pregame_active():
    """The pregame is up -- and still belongs to the running Cliffhanger round (END ROUND, a stopped
    show or an intermission drop it)."""
    if not _pre["on"]:
        return False
    if (_pre["round"] != state.round_index or state.round_type != "solo_challenge"
            or state.round_solo_game != "cliffhanger" or state.show_phase != "live" or state.show_background
            or state.intermission_active or state.win_sequence_active or active()):
        _pre["on"] = False
        _raise_volume()
        return False
    return True


def pregame_tick(now):
    """drivers/round_engine.py::update, every frame of a Cliffhanger round before its challenge has
    started: put the pregame up as soon as the round's music is playing."""
    if _pre["on"] or _pre["done_round"] == (state.show_session_id, state.round_index):
        pregame_active()
        return
    if not state.now_playing_path or state.show_first_song_pending_at or state.mode != state.MODE_DJ:
        return
    if state.medley_active or state.price_game_active or state.mystery_active or state.show_spin_active:
        return
    _pre.update(on=True, round=state.round_index, started=now, vol_before=None, beginning=False)
    if state.trivia_confirm_active:
        try:
            from inputs import gamepad
            gamepad.cancel_question()
        except Exception:
            pass
    print(f"[CLIFFHANGER] {state.round_name}: pregame -- title up, waiting for the host's BEGIN GAME.")


def _set_volume(v, seconds):
    from drivers import midi_driver
    state.music_volume = max(0, min(100, int(round(v))))
    midi_driver.tween_channel_faders_to(state.music_volume, seconds)


def pregame_fade():
    """FADE MUSIC: the music down to 1/4 of its volume (the old level is remembered)."""
    if not pregame_active():
        return False, "No Cliffhanger pregame running."
    if _pre["vol_before"] is None:
        _pre["vol_before"] = state.music_volume
        _set_volume(state.music_volume * config.CLIFF_PREGAME_FADE_FRACTION, config.CLIFF_PREGAME_FADE_SECONDS)
        print(f"[CLIFFHANGER] Pregame: music faded {_pre['vol_before']}% -> {state.music_volume}%.")
    return True, ""


def _raise_volume():
    if _pre["vol_before"] is not None:
        back = _pre["vol_before"]
        _pre["vol_before"] = None
        _set_volume(back, config.CLIFF_PREGAME_FADE_SECONDS)
        print(f"[CLIFFHANGER] Pregame: music back up to {back}%.")


def pregame_raise():
    """RAISE VOLUME: back to the level before FADE MUSIC."""
    if not pregame_active():
        return False, "No Cliffhanger pregame running."
    _raise_volume()
    return True, ""


def pregame_teams():
    """Tonight's teams, lowest night score first (the default pick is the first)."""
    from drivers import solo_challenge
    rows = [{"player_id": pid, "name": p.get("name") or p.get("initials") or "???",
             "night": int(state.show_cumulative_scores.get(pid, 0)) + int(p.get("score", 0)),
             "stakes": solo_challenge.stakes_for("cliffhanger", pid)}     # what they'd play for
            for pid, p in state.quiz_players.items() if not p.get("idle")]
    rows.sort(key=lambda r: (r["night"], r["name"].lower()))
    return rows


def pregame_begin(player_id):
    """BEGIN GAME: volume back up, the challenge starts (its first song plays at once) and the
    question wipes across the panels. Returns (ok, message)."""
    if not pregame_active():
        return False, "No Cliffhanger pregame running."
    teams = pregame_teams()
    if not player_id and teams:
        player_id = teams[0]["player_id"]
    _raise_volume()
    from drivers import solo_challenge
    _pre["beginning"] = True
    try:
        ok, msg = solo_challenge.start("cliffhanger", player_id)
    finally:
        _pre["beginning"] = False
    if ok:
        _pre.update(on=False, done_round=(state.show_session_id, state.round_index))
        print("[CLIFFHANGER] Pregame over -- BEGIN GAME.")
    return ok, msg


# ------------------------------------------------------------------ AUTO HOST
def _auto_path():
    import os
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), config.CLIFF_AUTO_HOST_FILE)


def auto_host():
    if _auto["on"] is None:
        try:
            with open(_auto_path(), encoding="utf-8") as f:
                _auto["on"] = bool(json.load(f).get("on"))
        except Exception:
            _auto["on"] = False
    return _auto["on"]


def set_auto_host(on):
    _auto["on"] = bool(on)
    try:
        with open(_auto_path(), "w", encoding="utf-8") as f:
            json.dump({"on": _auto["on"]}, f)
    except Exception as e:
        print(f"[CLIFFHANGER] Couldn't save the AUTO HOST setting: {e}")
    print(f"[CLIFFHANGER] AUTO HOST {'on' if _auto['on'] else 'off'}.")
    return _auto["on"]


def auto_tick(now):
    """drivers/round_engine.py::update, every frame of a Cliffhanger round: with AUTO HOST on, runs the
    host's part -- BEGIN GAME (lowest team) after the pregame has been up a while, then a medium
    player's guess on each song. Moving on between songs is already automatic."""
    if not auto_host():
        return
    if not active():
        if pregame_active() and now - _pre["started"] >= config.CLIFF_AUTO_BEGIN_SECONDS:
            teams = pregame_teams()
            ok, msg = pregame_begin(teams[0]["player_id"] if teams else "")
            print(f"[CLIFFHANGER] AUTO HOST: BEGIN GAME ({teams[0]['name'] if teams else 'no team'})"
                  + ("" if ok else f" failed: {msg}") + ".")
            if not ok:
                _pre["started"] = now      # try again after another wait, not every frame
        return
    if _c.get("phase") != "listen":
        return
    if _c.get("play") == "ready" and now - _c.get("listen_at", now) >= config.CLIFF_AUTO_START_SECONDS:
        print("[CLIFFHANGER] AUTO HOST: START SONG.")
        start_song()
    elif (_c.get("play") == "done" and not _c.get("auto_guessed")
          and now - _c.get("cut_at", now) >= config.CLIFF_AUTO_GUESS_SECONDS):
        off = int(round(abs(random.gauss(0.0, config.CLIFF_AUTO_GUESS_SD_YEARS))))
        year = max(1900, min(2100, int(_c["year"]) + random.choice((-1, 1)) * off))
        _c["auto_guessed"] = True          # once per song
        print(f"[CLIFFHANGER] AUTO HOST: guesses {year}.")
        guess(year)


def pregame_view():
    """/cliff's pregame panel (None when no pregame is up)."""
    if not pregame_active():
        return None
    return {"faded": _pre["vol_before"] is not None, "volume": state.music_volume,
            "volume_before": _pre["vol_before"], "teams": pregame_teams(), "round": state.round_name,
            "id": f"{state.show_session_id}:{_pre['round']}:{int(_pre['started'])}", "auto": auto_host()}
