import random
import re
import time

import config
from state import state
from drivers.music_library import music_library, sanitize_track_key
from drivers.factoid_engine import apply_mystery_identify_question
from drivers import lighting_engine
from drivers import net_health_engine

# Generic distractor names, used only if the loaded rekordbox.xml library
# doesn't have 3 other distinct artists to draw decoys from.
_GENERIC_DECOY_POOL = ["Unknown Artist", "N/A", "Not Sure", "None Of These"]

# Set by check_new_track(), consumed by update() -- holds (artist_key,
# artist_display) for a confidently-identified new artist whose teaser is
# waiting on state.mystery_defer_until (the announcement VO finishing) --
# see _start_mystery()'s docstring for the history of this mechanism.
_pending_mystery = None
# Song by an already-asked artist waiting for its own questions to start
# ({"key": track key, "at": time}); see _update_repeat_artist().
_pending_repeat = None
_REPEAT_SETTLE_SECONDS = 4.0


def _normalize_artist(artist):
    return str(artist).strip().lower()


def question_on_screen():
    """A regular quiz question is up on the panels (Game Mode with choices loaded).
    The Mystery Band teaser, and the song title it reveals, must never cut in
    front of it (Mark, 2026-11-17: a song title appeared over a live question).
    The identify-band question itself doesn't count: it IS the teaser."""
    return (state.mode == state.MODE_GAME and bool(state.factoid_choices)
            and state.factoid_category != "identify_band")


def check_new_track(title, artist, confident):
    """Per-frame poll (inputs/gamepad.py::process_events(), right after
    ensure_prefetch()): flags the Mystery Band teaser to arm the first time
    a confidently-identified artist appears who hasn't had a question asked
    about them yet this session. state.asked_artists is populated by
    drivers/factoid_engine.py::_apply_active_question() every time a
    question actually gets served (queue pull, auto-advance, price game, or
    offline fallback).

    2026-08-10/11 history: a first attempt deferred this until the FULL
    transition settled (crossfade + swell to 100% volume) so the 30s
    answer clock wouldn't start counting against dead transition time --
    reverted because that delay overshot and made the client timer start
    noticeably late. Re-attempted here tied to a narrower, more precise
    point instead: state.mystery_defer_until, set by drivers/
    deck_orchestrator.py to exactly when the announcement VO clip itself
    is expected to finish (sweeper overlap + VO length) -- not the longer
    full crossfade/swell completion. Only set for ANNOUNCED transitions;
    a plain crossfade has nothing to wait for and arms immediately, same
    as always. update() consumes the deferred arm once the deadline hits.

    Suppressed entirely during the post-win intermission (2026-08-11) --
    music keeps playing normally, but no new teaser arms until
    state.intermission_active clears (drivers/win_sequence_engine.py)."""
    if state.intermission_active:
        return
    if state.questions_suppressed or state.medley_active:
        return  # jukebox mode (auto-start / Setup box) or a running Dance Medley: no questions
    from drivers import round_engine
    if not round_engine.song_questions_on():
        return  # a "Wait, how much?" / Fastest Finger round asks its own questions
    if not confident or not artist:
        return
    if question_on_screen():
        return  # wait for the question to finish; re-checked every frame (track not marked yet)
    if net_health_engine.holding():
        return  # phones can't reach the game: try again once it recovers (re-checked every frame)

    track_key = state.factoid_track_key
    if not track_key or track_key == state.mystery_track_key:
        return  # already evaluated this exact track

    state.mystery_track_key = track_key
    if track_key and track_key == state.resume_skip_question_key:
        # RESUME (2026-12-15): the show came back on this song and its question was already graded.
        state.resume_skip_question_key = ""
        print(f"[MYSTERY BAND] Resumed song '{track_key}' -- its question was already played, none again.")
        return
    artist_key = _normalize_artist(artist)

    if track_key in state.mystery_asked_songs:
        # Not a mystery -- this SONG already had its teaser this show (2026-11-14:
        # was per-artist, which skipped e.g. a second Rolling Stones song).
        # (Old note: with no
        # teaser nothing used to start this song's quiz, so a show's second
        # song by an artist played through with no questions at all
        # (2026-11-12, "Maggie May" two songs after "Da Ya Think I'm Sexy").
        # update() asks the song's own questions once it has settled in.
        global _pending_repeat
        _pending_repeat = {"key": track_key, "at": time.time()}
        return
    _pending_repeat = None

    # Lighting sting starts the moment the teaser is committed to -- flash
    # white, fade to black, then hold the room dark for however long the
    # deferral runs, so the "Who is this?" reveal lands out of darkness
    # rather than over an already-running pattern.
    lighting_engine.trigger_mystery_blackout()

    if time.time() < state.mystery_defer_until:
        # Announced transition still has its VO playing -- defer arming
        # until update() sees the deadline pass, instead of starting now.
        global _pending_mystery
        _pending_mystery = (artist_key, artist)
        return

    _start_mystery(artist_key, artist)


def _start_mystery(artist_key, artist_display):
    # Beta-Fix Feature Set item 10: since a teaser can now be answered (and
    # auto-graded) without state.mode ever reaching MODE_GAME, this is also
    # a valid "next game entry" point for the post-win score reset -- not
    # just the explicit Btn6/force_game_mode paths in inputs/gamepad.py.
    # Lazy import: inputs.gamepad imports this module at its own top level,
    # so importing it back here at module scope would be circular.
    from inputs import gamepad
    gamepad._maybe_reset_after_win()

    # 2026-10-15: the teaser's own presentation (sparkling "Who is this?" ->
    # "Is this:" -> option cascade) only renders in DJ mode. If the previous
    # song's quiz was still on screen when this song's teaser armed (Game Mode
    # running through a track change), the identify question used to land in
    # that plain quiz view instead -- static "Who is this?" + four answers --
    # and the teaser then sat unresolved behind it (update() skips Game Mode)
    # until the quiz ended, when a stale "Reveal timeout" re-graded it and
    # flashed the reversed artist/title. Drop out of the stale quiz first so
    # the song's first question always gets the teaser presentation.
    if state.mode == state.MODE_GAME:
        print("[MYSTERY BAND] Previous quiz still on screen at the new song's teaser -- "
              "returning to DJ mode so the teaser presents properly.")
        state.mode = state.MODE_DJ
        state.fixture1_mode = "off"
        state.quiz_locked = False
        state.quiz_selected_index = -1
        state.active_option = None

    if state.factoid_track_key:
        state.mystery_asked_songs.add(state.factoid_track_key)
    state.mystery_active = True
    state.mystery_resolved = False
    state.mystery_started_at = time.time()
    state.mystery_artist_key = artist_key
    state.mystery_artist_display = artist_display
    state.mystery_reveal_until = 0.0
    state.mystery_identify_question = _build_identify_question(artist_display)

    # Beta-Fix Feature Set item 2: client phones can answer the instant the
    # teaser starts, without waiting for the operator to force Game Mode.
    # apply_mystery_identify_question() -> _apply_active_question() only
    # populates the question/choices/round-clock fields -- it never touches
    # state.mode, so the physical panels stay on the "Who is this?" teaser
    # (graphics/matrix_canvas.py) until someone actually answers.
    state.round_first_answer_at = 0.0
    apply_mystery_identify_question(state.mystery_identify_question)

    # "Who is this?" is now up -- end the blackout hold and fade the running
    # pattern back in underneath it.
    lighting_engine.release_mystery_blackout()

    print(f"[MYSTERY BAND] New artist this session: {artist_display!r} -- teaser armed "
          f"for {config.MYSTERY_REVEAL_TIMEOUT_SECONDS}s, answerable from clients immediately.")


def build_identify_fallback_question(artist_display):
    """Public wrapper around _build_identify_question(), for
    drivers/factoid_engine.py::load_exhausted_fallback_question() (one-shot
    AI query policy: offline fallback for a track whose AI query is
    EXHAUSTED) to reuse the same local-only "who is this band" question
    builder the Mystery Band teaser uses, without reaching into a private
    function. Returns None if artist_display is empty."""
    if not artist_display:
        return None
    return _build_identify_question(artist_display)


def _name_words(artist):
    return set(re.findall(r"\w+", str(artist).lower())) - {"the", "and", "feat", "ft", "featuring", "with"}


def _same_act(a, b):
    """"Queen" and "Queen & David Bowie": one name is inside the other, so both could be right."""
    wa, wb = _name_words(a), _name_words(b)
    return wa <= wb or wb <= wa


def _credit_list(name):
    """An artist tag that is really a credits list -- "loafers, Badjack, Maxim Schunk, Benny Goran Bror
    Andersson, ..." (2026-12-12) or "Fugees, Ms. Lauryn Hill, Wyclef Jean, Pras": four or more names, or
    too long to read as one act. Never a wrong answer. ("Crosby, Stills, Nash & Young" is fine.)"""
    return name.count(",") >= 3 or len(name) > 40


def _library_decoys(correct_artist, count, taken=()):
    """Ordinary wrong answers: library artists with a song tagged with this song's decade, some from
    the decade on either side (2026-12-01). Further decades only if those run out, or the song's own
    decade isn't known."""
    from drivers import music_metadata_engine
    from drivers.light_prefs_engine import decade_for
    decade = decade_for(state.factoid_track_key)
    distance = {}   # artist -> decades between their nearest song and this one
    for t in music_library.all_tracks():
        artist = (t.get("artist") or "").strip()
        if not artist or _credit_list(artist):
            continue
        label = (music_metadata_engine.get_metadata_for(sanitize_track_key(t["title"], artist)) or {}).get("decade") or ""
        d = abs(int(label[:4]) - decade) // 10 if decade and label[:4].isdigit() else 99
        distance[artist] = min(d, distance.get(artist, 99))
    tiers = {}
    for artist, d in distance.items():
        if not _same_act(artist, correct_artist):
            tiers.setdefault(d, []).append(artist)
    for names in tiers.values():
        random.shuffle(names)
    out = []
    while len(out) < count and any(tiers.values()):
        order = sorted(d for d, names in tiers.items() if names)
        if order[:2] == [0, 1] and random.random() < config.MYSTERY_NEIGHBOR_DECADE_CHANCE:
            order[0] = 1
        name = tiers[order[0]].pop()
        if not any(_same_act(name, o) for o in list(taken) + out):
            out.append(name)
    return out


def _era_decoys(correct_artist):
    """Now and then (config.MYSTERY_ERA_DECOY_CHANCE): one or two wrong answers from the wrong era
    altogether (drivers/era_decoys.py). Needs the song's decade; [] without it."""
    if random.random() >= config.MYSTERY_ERA_DECOY_CHANCE:
        return []
    from drivers import era_decoys
    from drivers.light_prefs_engine import decade_for
    decade = decade_for(state.factoid_track_key)
    if not decade:
        return []
    count = 2 if random.random() < config.MYSTERY_ERA_DECOY_SECOND_CHANCE else 1
    names = era_decoys.pick(decade, count, correct_artist)
    if names:
        print(f"[MYSTERY BAND] Out-of-era choice(s) for a {decade}s song: {', '.join(names)}")
    return names


def _build_identify_question(correct_artist):
    """Builds the "identify this band" question entirely locally from the
    loaded rekordbox.xml library -- no AI call, so it's instantly ready the
    moment Game Mode is entered anywhere inside the 10s teaser window."""
    if _credit_list(correct_artist):
        # 2026-12-12: a credits-list tag shows as its lead act ("Fugees", "Pitbull"), not the whole list
        lead = correct_artist.split(",")[0].strip()
        correct_artist = lead[:1].upper() + lead[1:] if lead else correct_artist
    correct_lower = correct_artist.strip().lower()
    era = _era_decoys(correct_artist)
    decoys = era + _library_decoys(correct_artist, 3 - len(era), era)

    fallback_pool = list(_GENERIC_DECOY_POOL)
    seen_lower = {correct_lower} | {d.lower() for d in decoys}
    while len(decoys) < 3 and fallback_pool:
        candidate = fallback_pool.pop(0)
        if candidate.lower() not in seen_lower:
            decoys.append(candidate)
            seen_lower.add(candidate.lower())

    choices = [correct_artist] + decoys
    random.shuffle(choices)

    from drivers.factoid_engine import clip_choices
    _short, _long = clip_choices(choices, "Who is this?")
    return {
        **_long,
        "headline": "mystery band",
        "full": "",
        "question": "Who is this?",
        "choices": _short,
        "correct_index": choices.index(correct_artist),
        "release_year": None,
        "category": "identify_band",
        "ts": time.time(),
    }


def _round_song_questions_on():
    from drivers import round_engine
    return round_engine.song_questions_on()


def _update_repeat_artist(now):
    """A live show's song by an artist already asked about: no "Who is
    this?" teaser, so start the song's own questions once the announcement
    is over and the song has been heard for a moment. Only questions not yet
    asked this show count, so going back with PREVIOUS TRACK asks nothing."""
    global _pending_repeat
    p = _pending_repeat
    if (p["key"] != state.factoid_track_key or now - p["at"] > 90.0
            or state.questions_suppressed or state.medley_active or state.intermission_active
            or state.show_phase != "live" or state.mode != state.MODE_DJ
            or state.game_winner_player_id or not _round_song_questions_on()):
        _pending_repeat = None
        return
    if state.mystery_active or now < max(state.mystery_defer_until, p["at"]) + _REPEAT_SETTLE_SECONDS:
        return
    _pending_repeat = None
    from drivers import ask_questions
    fresh = [q for q in (state.track_question_queue or ask_questions._song_questions(p["key"]))
             if q.get("question") not in state.asked_question_texts]
    if not fresh:
        return
    print(f"[MYSTERY BAND] Song already had its teaser this show -- no teaser; "
          f"starting this song's {len(fresh)} unasked question(s).")
    ask_questions._ask_now()


def update(now):
    """Per-frame poll -- called from inputs/gamepad.py::process_events()
    alongside price_game_engine.update(). First fires any teaser still
    waiting on state.mystery_defer_until (the announcement VO finishing --
    see check_new_track()'s docstring), then advances the 10s teaser
    window into the reveal-blink, then back to standard DJ mode display."""
    global _pending_mystery, _pending_repeat
    if _pending_mystery is not None and now >= state.mystery_defer_until and not question_on_screen():
        artist_key, artist_display = _pending_mystery
        _pending_mystery = None
        _start_mystery(artist_key, artist_display)

    if _pending_repeat is not None:
        _update_repeat_artist(now)

    if not state.mystery_active:
        return

    if state.mode == state.MODE_GAME:
        if state.factoid_category != "identify_band":
            # Game Mode moved on to other questions (the identify question
            # was graded/replaced) -- this teaser can no longer resolve on
            # its own, and left armed it would later re-grade a finished
            # round and flash a stale reveal. Retire it.
            state.mystery_active = False
            state.mystery_resolved = False
            state.mystery_identify_question = None
        return  # entered via enter_game_from_mystery(); rendering already switched over

    elapsed = now - state.mystery_started_at

    # Reveal as soon as EITHER everyone's answered OR the timeout hits,
    # whichever comes first (2026-08-12 fix): drivers/live_round_engine.py
    # already auto-grades this round (state.quiz_locked -> True) the
    # instant every connected phone has locked in, completely independent
    # of this reveal timer -- previously the panels kept hiding the artist
    # behind "Who is this?" for the full MYSTERY_REVEAL_TIMEOUT_SECONDS
    # regardless, even after the round was already graded and the scores
    # were in, which read as the board just being slow/stuck.
    if not state.mystery_resolved and state.quiz_locked:
        state.mystery_resolved = True
        state.mystery_reveal_until = now + config.MYSTERY_REVEAL_BLINK_SECONDS
        print(f"[MYSTERY BAND] Everyone answered -- showing {state.mystery_artist_display!r}.")
    elif not state.mystery_resolved and elapsed >= config.MYSTERY_REVEAL_TIMEOUT_SECONDS:
        state.mystery_resolved = True
        state.mystery_reveal_until = now + config.MYSTERY_REVEAL_BLINK_SECONDS
        print(f"[MYSTERY BAND] Reveal timeout -- showing {state.mystery_artist_display!r}.")
        # 2026-09-18 fix: this branch used to leave quiz_locked False, so
        # drivers/live_round_engine.py::is_round_active() kept reporting the
        # round as live for the ~25s gap until ITS OWN separate 40s deadline
        # (MYSTERY_QUESTION_TIMEOUT_SECONDS) finally forced a grade -- even
        # though the panels already visually show the answer the instant
        # THIS timeout fires. A panel press in that gap (e.g. red, whose
        # real job is "next song" -- drivers/simon_engine.py::poll_hardware())
        # got captured by is_round_active() and misrouted into re-grading
        # the already-revealed question. Closing the round here, symmetric
        # with the "everyone answered" branch above (which relies on
        # quiz_locked already being True), fixes both that misrouting and
        # the fairness gap where phone players could keep answering using
        # what they just saw revealed on screen. Reuses the exact same
        # forced-grade call drivers/live_round_engine.py's own 40s deadline
        # already makes -- no new grading logic, just triggered promptly.
        #
        # state.round_timed_out = True (2026-09-18 fix): this reveal timeout
        # (15s) always fires well before live_round_engine.py's own 40s
        # round_deadline_at watchdog ever gets a chance to -- grade_quiz_
        # selection() below locks the round immediately, so is_round_active()
        # goes False and that watchdog never runs at all for this question.
        # Without setting the flag here too, inputs/gamepad.py's wrong-answer
        # buzzer suppression (keyed off state.round_timed_out, since a timed-
        # out round's own visual never blames a specific wrong pick) never
        # saw this as a timeout and buzzed anyway on every unanswered "Is
        # this:" teaser -- confirmed live on the mystery/identify question.
        state.round_timed_out = True
        from inputs import gamepad  # local import -- gamepad.py imports this module, avoid a cycle
        gamepad.grade_quiz_selection(forced=True)

    if state.mystery_resolved and now >= state.mystery_reveal_until:
        state.mystery_active = False


def reveal_stage(now):
    """"Who is this?" reveal timing (2026-09-16): purely derived from
    state.mystery_started_at + fixed config durations, no new mutable state
    -- same "engine exposes elapsed-time math, renderers just call it"
    convention as e.g. drivers/wled_engine.py::_apply_intro()'s beat timing.
    Both graphics/matrix_canvas.py (panel text/colors) and drivers/
    wled_engine.py (marquee) call this so the two stay in lockstep without
    duplicating the timing logic in either place.

    Returns ("sparkle" | "solid" | "cascade" | "done", revealed_count):
      sparkle -- panels 1+2 show a sparkly "Who is this?"; panels 3-6 blank.
      solid   -- panels 1+2 settle to a solid "Is this:"; panels 3-6 still blank.
      cascade -- panels 3-6 reveal one at a time, in button order (green/
                 red/yellow/blue); revealed_count (1-3) is how many so far.
      done    -- all 4 revealed (naturally, by finishing the cascade) OR the
                 round is no longer live (graded early by a button/phone
                 answer, or state.mystery_active has gone False entirely,
                 e.g. the post-answer reveal-blink window) -- revealed_count
                 is always 4 here, callers should render the normal fully-
                 revealed answer panels (graphics/matrix_canvas.py::
                 _draw_answer_choice_panels already handles selected/locked/
                 graded looks unchanged)."""
    if not is_teaser_live():
        return "done", 4
    elapsed = now - state.mystery_started_at
    if elapsed < config.MYSTERY_SPARKLE_SECONDS:
        return "sparkle", 0
    elapsed -= config.MYSTERY_SPARKLE_SECONDS
    if elapsed < config.MYSTERY_SOLID_SECONDS:
        return "solid", 0
    elapsed -= config.MYSTERY_SOLID_SECONDS
    step = int(elapsed // config.MYSTERY_CASCADE_STEP_SECONDS) + 1
    if step >= 4:
        return "done", 4
    return "cascade", step


def is_teaser_live():
    """True only during the still-unresolved 10s window -- the window in
    which Btn2 should force the identify-band question in first."""
    return state.mystery_active and not state.mystery_resolved


def enter_game_from_mystery():
    """Btn2 hook (inputs/gamepad.py::handle_normal_trivia_button()): called
    instead of the normal queue-pull path whenever is_teaser_live() is True.
    (Btn6 is a dedicated Price Game trigger and doesn't check this at all --
    see inputs/gamepad.py::handle_quiz_gate_button().) Forces the prebuilt
    "identify this band" question in as the active round question, re-sorts
    the remaining cached queue for this track by the Mystery Band
    question-priority hierarchy, and ends the teaser."""
    question = state.mystery_identify_question
    if question is None:
        return False

    if not state.round_first_answer_at:
        # Nobody's answered the teaser-answering window yet -- safe (and
        # correct, it also resets the 30s round timer) to (re)apply. If a
        # client already answered, skip re-applying so we don't wipe out
        # their already-locked-in selection out from under them.
        apply_mystery_identify_question(question)
    _sort_queue_by_priority()

    state.mystery_active = False
    state.mystery_resolved = False
    state.mystery_identify_question = None
    print("[MYSTERY BAND] Identify-band question served -- queue re-sorted by priority hierarchy.")
    return True


def cancel():
    """Admin CANCEL QUESTION: drop a pending or running "Who is this?"
    teaser without grading it. Returns True if one was cancelled."""
    global _pending_mystery
    had = state.mystery_active or _pending_mystery is not None
    _pending_mystery = None
    state.mystery_active = False
    state.mystery_resolved = False
    state.mystery_identify_question = None
    state.mystery_reveal_until = 0.0
    lighting_engine.release_mystery_blackout()
    return had


def end_mystery_after_grade():
    """Post-grade hook (inputs/gamepad.py::_maybe_advance_from_mystery_
    grade(), called the instant ANY grading path -- physical panel button,
    phone, or timeout -- finishes with the mystery round). Unlike
    enter_game_from_mystery() above (the Btn2-during-teaser hook, which
    deliberately (re)applies the identify question as a FRESH, unanswered
    round with a restarted 30s clock), this must NOT touch state.mystery_
    identify_question at all -- the round it belongs to has ALREADY been
    graded (state.quiz_locked is already True by the time this runs).

    Bug fixed here (2026-09-17, confirmed live): the shared code used to
    route this same post-grade case through enter_game_from_mystery(),
    whose "if not state.round_first_answer_at: apply_mystery_identify_
    question(question)" guard is ALWAYS true for a physical-button-only
    grade (state.round_first_answer_at is only ever set by a phone's own
    answer submission, web/remote_server.py -- never by the panel
    buttons) -- so re-applying reset quiz_locked back to False and
    restarted the exact same "Who is this?" question from scratch with a
    fresh timer, which read as "it just asks the same question again"
    instead of letting graphics/matrix_canvas.py's normal post-grade
    celebration/stats hold run and hand off to drivers/factoid_engine.py::
    advance_to_next_queued_question() for a genuinely NEW question.

    Just the bookkeeping enter_game_from_mystery() otherwise shares:
    re-sorts the remaining cached queue by the Section 2 priority
    hierarchy and ends the teaser."""
    _sort_queue_by_priority()
    state.mystery_active = False
    state.mystery_resolved = False
    state.mystery_identify_question = None


def _sort_queue_by_priority():
    """Section 2 hierarchy: Geography > Date/Release Year > True/False >
    Real Name/Stage Name. Categories not in the map (career_stat,
    song_meaning) sort last, in their original relative order (stable sort)."""
    priority = config.MYSTERY_CATEGORY_PRIORITY
    state.track_question_queue.sort(key=lambda q: priority.get(q.get("category", ""), 99))
