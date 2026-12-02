"""drivers/idle_cycle_engine.py
Idle-matrix content cycle for panels 3-6 in DJ mode: START GAME prompt ->
leaderboard (paginated, ranked by score) -> dancing animations -> loop.
Fills the panel space that used to just always show dancing animations
(Beta-Fix Feature Set, item 1/4).

Phase machine shaped like drivers/westminster_engine.py: explicit phase +
phase_started_at, elapsed-time driven (not wall-clock modulo, which would
skip/duplicate leaderboard pages if a player joins mid-cycle). update() is
polled every frame from inputs/gamepad.py::process_events(), gated to only
advance while state.mode == state.MODE_DJ so it doesn't drift while a game
or Space Invaders is running."""
import math

import config
from state import state


def _leaderboard_page_count():
    if not state.quiz_players:
        return 0
    return math.ceil(len(state.quiz_players) / config.IDLE_LEADERBOARD_PAGE_SIZE)


def _panel_name(p):
    """The full team name for the panels (teams that joined before LED_MAX went up still have a
    12-letter cut in "initials"); falls back to the stored initials."""
    from drivers import player_profile
    return player_profile.led_name(p.get("name") or "") or p.get("initials", "???")


def _page_hold_seconds(page):
    """2026-11-24 (operator): a leaderboard page stays up until its longest name has scrolled all
    the way through once -- never less than IDLE_LEADERBOARD_PAGE_SECONDS."""
    from graphics.text_render import scroll_pass_duration
    hold = config.IDLE_LEADERBOARD_PAGE_SECONDS
    ranked = ranked_players()
    start = page * config.IDLE_LEADERBOARD_PAGE_SIZE
    for i, p in enumerate(ranked[start:start + config.IDLE_LEADERBOARD_PAGE_SIZE]):
        label = f"{start + i + 1}-{p['initials']}"
        try:
            hold = max(hold, scroll_pass_duration(label, config.PANEL_W) + 0.5)
        except Exception:
            pass
    return hold


def _goal_page_count():
    if not state.quiz_players:
        return 0
    return math.ceil(min(len(state.quiz_players), 4) / config.IDLE_GOAL_PAGE_SIZE)


def _enter_phase(phase, now):
    state.idle_cycle_phase = phase
    state.idle_cycle_phase_started_at = now
    if phase == "leaderboard":
        state.idle_cycle_leaderboard_page = 0
    elif phase == "goal":
        state.idle_cycle_goal_page = 0
    elif phase == "dancing":
        # Technical Dreams: every other dancing turn is a slice of the
        # four-panel demo, which sets its own length (graphics/technical_dreams.py).
        from graphics import technical_dreams, animations
        state.idle_dance_seconds = technical_dreams.on_dancing(now) or config.IDLE_DANCE_SECONDS
        animations.on_dancing_turn()   # a new hand of single-panel animations each return


def update(now):
    if state.mode != state.MODE_DJ:
        return

    if state.idle_cycle_phase_started_at == 0.0:
        # First call this run -- state.py's default is a 0.0 placeholder,
        # not a real timestamp; start the clock now instead of computing
        # elapsed against the Unix epoch (which would immediately trip
        # every phase's timeout on the very first frame).
        state.idle_cycle_phase_started_at = now

    # Auto-advance after quiz: after a question round, show the leaderboard
    # from the top so "reviewed" means it was actually seen.
    from drivers import auto_dj_engine
    if state.autoadv_need_leaderboard and auto_dj_engine.quiz_advance_enabled():
        state.autoadv_need_leaderboard = False
        if state.quiz_players:
            _enter_phase("leaderboard", now)
        else:
            state.autoadv_leaderboard_reviewed = True  # nobody to rank

    elapsed = now - state.idle_cycle_phase_started_at
    phase = state.idle_cycle_phase

    if phase == "start_game":
        if elapsed >= config.IDLE_START_GAME_SECONDS:
            if state.quiz_players:
                _enter_phase("leaderboard", now)
            else:
                _enter_phase("dancing", now)

    elif phase == "leaderboard":
        if elapsed >= _page_hold_seconds(state.idle_cycle_leaderboard_page):
            page_count = _leaderboard_page_count()
            next_page = state.idle_cycle_leaderboard_page + 1
            if page_count == 0 or next_page >= page_count:
                state.autoadv_leaderboard_reviewed = state.autoadv_questions_asked > 0
                # The points scorecard ("goal" pages) is retired (2026-12-02, operator: it "takes forever
                # to go through"); config.IDLE_GOAL_PAGES_ENABLED = True brings it back.
                _enter_phase("goal" if config.IDLE_GOAL_PAGES_ENABLED else "dancing", now)
            else:
                state.idle_cycle_leaderboard_page = next_page
                state.idle_cycle_phase_started_at = now

    elif phase == "goal":
        if elapsed >= config.IDLE_GOAL_PAGE_SECONDS:
            page_count = _goal_page_count()
            next_page = state.idle_cycle_goal_page + 1
            if page_count == 0 or next_page >= page_count:
                _enter_phase("dancing", now)
            else:
                state.idle_cycle_goal_page = next_page
                state.idle_cycle_phase_started_at = now

    elif phase == "dancing":
        if elapsed >= state.idle_dance_seconds:
            _enter_phase("start_game", now)

    else:
        # Unknown/uninitialized phase -- recover to a known-good state.
        _enter_phase("start_game", now)


def ranked_players():
    """Returns state.quiz_players.values() sorted by score descending, each
    as {"initials": str, "score": int}. Ties keep dict insertion order
    (Python dicts preserve insertion order, and sort() is stable)."""
    return sorted(
        ({"initials": _panel_name(p), "score": p.get("score", 0)}
         for p in state.quiz_players.values() if not p.get("idle")),
        key=lambda p: p["score"],
        reverse=True,
    )
