import os
import sys
import math
import time
import random
import pygame

# Dev canvas simulator: initialize the window pinned to the screen's
# top-left corner (0, 0) BEFORE pygame.display.set_mode() creates it --
# SDL reads this env var at window-creation time, so it has to be set
# first. Fixed placement keeps the OCR pixel/coordinate math in
# drivers/rekordbox_driver.py (crop ratios measured against Rekordbox's own
# window position) from drifting if the simulator window ever gets dragged.
os.environ["SDL_VIDEO_WINDOW_POS"] = "0,0"

from config import (
    MATRIX_WIDTH, MATRIX_HEIGHT, PIXEL_SCALE, GAP, WINDOW_W, WINDOW_H,
    RED_FULL, RED_DIM, RED_OFF, BLACK, PANELS, TOP_COMBINED,
    TOP_CYCLE_TRACK_SECONDS, TOP_CYCLE_FACTOID_SECONDS,
    STATUS_PANEL_HOLD_SECONDS, TOP_SHOW_FACTOID_PAGE,
    TEMPO_FLASH_DECAY_SECONDS, HOT_TRACK_FLASH_PHASE_SECONDS,
    QUIZ_CELEBRATION_HOLD_SECONDS, QUIZ_STATS_HOLD_SECONDS,
    QUIZ_TF_CORRECTION_HOLD_SECONDS, QUIZ_WRONG_ANSWER_HOLD_SECONDS,
    BRANDING_OVERLAY_INTERVAL_SECONDS, BRANDING_OVERLAY_DURATION_SECONDS,
    BRANDING_ASSEMBLY_DURATION_SECONDS, DJ_COLOR_PALETTE,
    MYSTERY_REVEAL_BLINK_PERIOD_SECONDS,
    TEMPO_PERIOD_DEFAULT_SECONDS,
    SI_PLAYER_WIDTH, SI_PLAYER_HEIGHT, SI_PLAYER_Y_FROM_BOTTOM, SI_INVADER_SIZE,
    SI_ROW23_GAP_PX, PANEL_W, PANEL_H,
    CANVAS_WINDOW_TITLE, BTN1_STATUS_PULSE_INTERVAL_SECONDS,
)
import config
from state import state
from drivers.deck_orchestrator import get_now_playing as get_rekordbox_track
from drivers.factoid_engine import build_mock_question, advance_to_next_queued_question, has_next_queued_question, question_reveal_count
from drivers.branding_engine import get_current_text
from drivers.announcement_engine import get_text_for as get_announcement_text_for
from drivers import led_bridge
from drivers import power_monitor
from drivers.dmx_driver import dmx
from drivers import tunnel_engine
from drivers import oz_story
from graphics import oz_scene
from drivers import net_health_engine
from drivers import idle_cycle_engine
from drivers import mystery_band_engine
from graphics.text_render import (
    draw_marquee, wrap_two_lines, draw_bitmap_text, text_width, char_width, fit_text,
    scroll_pass_duration, GLYPH_GAP, GLYPH_HEIGHT,
)
from graphics.animations import (
    render_panel_animation, deal_panel_animations,
    anim_coin_pop,
    anim_bold_star, anim_bold_dollar, anim_arrow_down,
)
from graphics import overlay_panel
from graphics import technical_dreams
from graphics import triviacade_intermission
from graphics import simon_trip
from graphics import secondary_canvas

# Initialize Pygame Display Engine
if config.PRACTICE_RIG:
    # Practice rig: the TV is drawn by a separate process (graphics/rig_view.py,
    # fed by graphics/rig_feed.py), so this window stays hidden and unused.
    screen = pygame.display.set_mode((WINDOW_W, WINDOW_H), pygame.HIDDEN)
else:
    screen = pygame.display.set_mode((WINDOW_W, WINDOW_H))
pygame.display.set_caption(CANVAS_WINDOW_TITLE)


def _pin_window_always_on_top():
    """Pygame has no native Always-On-Top flag, so pin the actual OS window
    via the Win32 API once it exists. Originally kept the simulator layered
    above Rekordbox and every other desktop window so its fixed top-left
    position (and therefore the OCR crop coordinates measured against it)
    could never get buried/occluded by a window click. Rekordbox OCR
    (drivers/rekordbox_driver.py) is gone -- native track detection doesn't
    care about window position/Z-order at all -- so this is no longer
    called at import time (2026-08-11, "relax window focus"). Left in place,
    unused, in case a future reason to pin the window comes up. Best-effort:
    a non-Windows box or a missing pywin32 install just leaves the window
    in normal Z-order."""
    try:
        import win32gui
        import win32con
        hwnd = pygame.display.get_wm_info()["window"]
        win32gui.SetWindowPos(
            hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0,
            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE,
        )
        print("[CANVAS] Simulator window pinned Always-On-Top at (0, 0).")
    except Exception as e:
        print(f"[CANVAS] Could not set Always-On-Top (non-Windows or pywin32 missing?): {e}")

matrix_surface = pygame.Surface((MATRIX_WIDTH, MATRIX_HEIGHT))

LINE_H = 8  # two 8px rows fit exactly in a 16px-tall panel

# DJ-mode top-display page cycling: page 0 = artist/title, page 1 = factoid.
_top_cycle_start = time.time()
_top_cycle_track_key = None

# Panel 3's AI-pipeline status indicator is transient: it holds for
# STATUS_PANEL_HOLD_SECONDS after the status changes, then panel 3 rejoins the
# random animation deal so all four bottom panels keep moving. Panel 3 was
# picked (rather than panel 2) so panels 1+2 can stay a single 64x16 text
# surface -- see _render_dj_mode.
_status_signature = None
_status_until = 0.0

# ==========================================
# DJ-MODE / DMX TEMPO BEAT-SYNC (Section 3)
# ==========================================
# The idle panel animations (graphics/animations.py) and the Mystery Band
# question-mark cycle were all originally tuned against the wall clock.
# Rather than rewrite every animation's internal period constants, this
# accumulator advances at a speed relative to the DJ-mode tap-tempo period
# (drivers/lighting_engine.py already drives the DMX uplighting themes off
# state.dj_tempo_period directly) -- at the default tempo it advances 1:1
# with real time (so nothing changes for a DJ who never taps tempo), and
# speeds up/slows down proportionally as the tap tempo gets faster/slower,
# putting the matrix's frame steps in lockstep with the DMX beat clock.
_beat_clock_accum = 0.0
_beat_clock_last_t = None


def _advance_beat_clock(real_t):
    global _beat_clock_accum, _beat_clock_last_t
    if _beat_clock_last_t is None:
        _beat_clock_last_t = real_t
    dt = max(0.0, real_t - _beat_clock_last_t)
    _beat_clock_last_t = real_t
    speed = TEMPO_PERIOD_DEFAULT_SECONDS / max(0.05, state.dj_tempo_period)
    _beat_clock_accum += dt * speed
    return _beat_clock_accum


def _get_top_page(has_factoid):
    # Page 0 is artist/track. Unless the factoid page is explicitly enabled in
    # config, panels 1+2 stay on page 0 permanently so the pair is always the
    # artist/track headline using the full 64px width.
    if not (has_factoid and TOP_SHOW_FACTOID_PAGE):
        return 0
    elapsed = time.time() - _top_cycle_start
    cycle = TOP_CYCLE_TRACK_SECONDS + TOP_CYCLE_FACTOID_SECONDS
    phase = elapsed % cycle
    return 0 if phase < TOP_CYCLE_TRACK_SECONDS else 1


def _current_track():
    """(title, artist) for the deck currently up on the crossfader."""
    if state.show_practice_hold:      # the practice song plays on its own stream, not a deck (2026-12-04)
        return config.PRACTICE_SONG
    track_info = get_rekordbox_track()
    if isinstance(track_info, tuple):
        return track_info[0], track_info[1]
    return str(track_info), ""


def _render_dj_mode(t):
    global _top_cycle_track_key, _top_cycle_start
    global _status_signature, _status_until

    song_title, artist_name = _current_track()

    # Quiz/factoid content is no longer fetched automatically here -- it's
    # gated behind DJ-mode Btn6 (see inputs/gamepad.py::handle_quiz_gate_button),
    # so no API call is spent just by having a confident track on screen.
    has_factoid = bool(state.factoid_headline)

    track_key = f"{song_title}|{artist_name}"
    if track_key != _top_cycle_track_key:
        _top_cycle_track_key = track_key
        _top_cycle_start = t
        # New track -> deal a fresh hand of animations across panels 3-6.
        deal_panel_animations()
        # New track -> force a DJ-mode uplighting color rotation across all
        # three fixture types (DMX/marquee/outline), same palette Btn7
        # cycles through manually per whichever is currently selected (see
        # inputs/gamepad.py::handle_color_cycle) -- these three used to be
        # one shared dj_color_index; rotating all three here preserves the
        # existing "whole rig visibly shifts color on a new track" look
        # rather than only shifting whichever fixture Btn7 last targeted.
        # A saved per-song preference (drivers/light_prefs_engine.py::
        # apply_prefs_for) can still override any of these afterward.
        state.dmx_color_index = (state.dmx_color_index + 1) % len(DJ_COLOR_PALETTE)
        state.marquee_color_index = (state.marquee_color_index + 1) % len(DJ_COLOR_PALETTE)
        state.accent_color_index = (state.accent_color_index + 1) % len(DJ_COLOR_PALETTE)

    # Mystery Band teaser (Section 2, drivers/mystery_band_engine.py): while
    # the 10s window is still live, panels 1+2 hide the title behind "Who is
    # this?" and panels 3-6 loop the question-mark/original cycle instead of
    # the normal display below. Once it times out unanswered, the reveal
    # phase blinks the real title (inverted colors) on panels 1+2 while the
    # bottom panels immediately resume their normal animations.
    mystery_live = state.mystery_active and not state.mystery_resolved
    mystery_reveal = state.mystery_active and state.mystery_resolved

    # Story song (drivers/oz_story.py): the top panels act out the song
    # instead of showing title/artist.
    story_pos = oz_story.position(t)

    # Panels 1+2 are driven as one logical 64x16 surface, two 8px lines tall,
    # so artist and title each get the full double-panel width instead of
    # being crammed into 32px -- except during the periodic branding
    # takeover below, which uses the combined surface as a single line.
    if story_pos is not None and oz_story.fullscreen(story_pos):
        # The tornado finale takes all six panels: one 64x48 picture sliced
        # onto the three rows (the lower panels draw nothing of their own).
        full = oz_scene.render_full(story_pos, t)
        for k, pid in enumerate((1, 3, 5)):
            matrix_surface.blit(full, (0, PANELS[pid][1]), (0, k * 16, 64, 16))
    elif story_pos is not None:
        matrix_surface.blit(oz_scene.render(story_pos, t), TOP_COMBINED[:2])
    elif mystery_live:
        _render_mystery_top(t)
    elif mystery_reveal:
        tx, ty, tw, th = TOP_COMBINED
        line1_rect = (tx, ty, tw, LINE_H)
        line2_rect = (tx, ty + LINE_H, tw, LINE_H)
        blink_on = int(t / MYSTERY_REVEAL_BLINK_PERIOD_SECONDS) % 2 == 0
        draw_marquee(matrix_surface, "dj_top_artist", artist_name, line1_rect, invert=blink_on)
        draw_marquee(matrix_surface, "dj_top_title", song_title, line2_rect, invert=blink_on)
    elif state.announcement_banner_from <= t < state.announcement_banner_until:
        # Announcement tag-phrase banner: a single-line plain text string
        # across the top 2 panels, right after a station-announcement VO's
        # board-wipe finishes. Takes priority over the periodic branding
        # takeover below since it's a short one-shot window tied to a
        # specific transition, not a recurring cycle. Diagnostic fallback
        # (2026-08-10): if the saved text ever comes back empty, show a
        # visible placeholder on the actual display instead of a silent
        # blank strip -- makes it obvious from the rig itself whether this
        # render path is even being reached vs. the text just being blank.
        banner_text = (state.announcement_banner_text_override
                       or get_announcement_text_for(state.last_announcement_filename)
                       or "[NO ANNOUNCEMENT TEXT SET]")
        draw_marquee(matrix_surface, "announcement_banner", banner_text, TOP_COMBINED, align="center")
    elif state.intermission_active:
        # Post-win intermission (2026-11-13): 1+2 and 3+4 play the TRIVIACADE
        # scenes (graphics/triviacade_intermission.py) instead of sitting
        # blank. Call-outs above (banner, mystery) still punch over the top.
        # 2026-12-17 (operator): the song title + artist slide in over the top strip at least twice
        # per intermission song (graphics/now_playing_card.py); the scenes carry on on 3+4.
        from graphics import now_playing_card
        _card = now_playing_card.frame(time.time(), song_title, artist_name, state.now_playing_started_at,
                                       state.auto_dj_track_duration, track_key)
        if _card is not None:
            from graphics.technical_dreams import blit_mask
            blit_mask(matrix_surface, TOP_COMBINED[0], TOP_COMBINED[1], _card)
        elif triviacade_intermission.showing_stats(time.time()):
            _render_intermission_stat(0, TOP_COMBINED)
        else:
            triviacade_intermission.render_top(matrix_surface, TOP_COMBINED, time.time())
    elif state.idle_cycle_phase == "goal" and not state.intermission_active:
        # GOAL PAGE header: "ROUND N" / "<win score> pt to WIN" -- the
        # panels 3-6 scorecard is drawn by _render_idle_cycle_panel().
        # Suppressed during intermission (2026-08-12 fix): every score was
        # just reset to 0 for the NEXT game, so "ROUND N / N pt to WIN"
        # showing up here read as stale/wrong info rather than a genuine
        # goal page -- panels 5+6 already carry the real "NEXT GAME M:SS"
        # countdown during this window, this just leaves 1+2 blank instead
        # of fighting it with unrelated numbers.
        tx, ty, tw, th = TOP_COMBINED
        line1_rect = (tx, ty, tw, LINE_H)
        line2_rect = (tx, ty + LINE_H, tw, LINE_H)
        draw_marquee(matrix_surface, "goal_round", f"ROUND {state.game_round_number}", line1_rect, align="center")
        draw_marquee(matrix_surface, "goal_score", f"{state.game_win_score}pt to WIN", line2_rect, align="center")
    elif state.idle_cycle_phase == "goal" and state.intermission_active:
        pass  # blank top strip -- see comment above
    elif _branding_overlay_active(t) and get_current_text():
        _render_dj_branding_assembly(t)
    else:
        tx, ty, tw, th = TOP_COMBINED
        line1_rect = (tx, ty, tw, LINE_H)
        line2_rect = (tx, ty + LINE_H, tw, LINE_H)

        page = _get_top_page(has_factoid)
        if page == 1:
            fact1, fact2 = wrap_two_lines(state.factoid_headline, tw)
            draw_marquee(matrix_surface, "dj_top_fact1", fact1, line1_rect)
            draw_marquee(matrix_surface, "dj_top_fact2", fact2, line2_rect)
        elif artist_name:
            draw_marquee(matrix_surface, "dj_top_artist", artist_name, line1_rect)
            draw_marquee(matrix_surface, "dj_top_title", song_title, line2_rect)
        else:
            # No artist parsed yet -- let the title use both lines rather than
            # leaving half the surface dark.
            title1, title2 = wrap_two_lines(song_title, tw)
            draw_marquee(matrix_surface, "dj_top_title_only1", title1, line1_rect)
            draw_marquee(matrix_surface, "dj_top_title_only2", title2, line2_rect)

    # Refresh panel 3's status hold window whenever the AI pipeline's verdict
    # for the current track changes.
    kind = _status_kind()
    signature = (kind, state.factoid_track_key)
    if signature != _status_signature:
        _status_signature = signature
        _status_until = (t + STATUS_PANEL_HOLD_SECONDS) if kind else 0.0

    # DMX tempo beat-sync (Section 3): the idle animations and the Mystery
    # Band question-mark cycle both run off this beat-locked clock instead
    # of the raw wall clock `t`, so their frame steps stay in lockstep with
    # the DJ-mode tap-tempo period driving the DMX uplighting.
    anim_t = _advance_beat_clock(t)

    if mystery_live:
        _render_mystery_panels(t, anim_t)
    else:
        for pid in (3, 4, 5, 6):
            rect = PANELS[pid]
            if pid == 3 and (state.btn1_hold_overlay_active or t < state.btn1_hold_overlay_until):
                # Btn1 hold (+ its 10s post-release persistence window):
                # confidence/availability status overlay -- highest priority
                # on panel 3, takes over even the AI-pipeline status indicator.
                _render_btn1_status_overlay(rect, t)
            elif pid == 4 and state.btn3_swear_toggle_active:
                # Btn3 held: swear-tag toggle confirmation on the last-played
                # announcement clip (no persistence -- hides the instant the
                # button is released). Panel 4 has no other override in this
                # chain, so this doesn't fight anything on panel 3.
                _render_swear_toggle_overlay(rect, t)
            elif pid == 6 and t < state.vol_overlay_until:
                _draw_volume_overlay(rect)
            elif pid == 3 and t < state.auto_dj_overlay_until:
                # Section 4: Gamepad Btn4 Auto-DJ toggle confirmation.
                draw_marquee(matrix_surface, "auto_dj_overlay", state.auto_dj_overlay_text,
                             rect, align="center")
            elif pid == 3 and t < state.auto_announce_overlay_until:
                # Gamepad Btn1 Auto-Announcement toggle confirmation ("v ON"/"v OFF").
                draw_marquee(matrix_surface, "auto_announce_overlay", state.auto_announce_overlay_text,
                             rect, align="center")
            elif pid == 3 and kind and t < _status_until:
                _render_status_panel(rect, t, kind)
            elif (pid in (3, 4) and state.intermission_active and story_pos is None
                  and triviacade_intermission.showing_stats(time.time())):
                # Stats page: panels 3+4 read as one 64x16 line pair (drawn once, from 3).
                if pid == 3:
                    _render_intermission_stat(1, (0, PANELS[3][1], 64, PANELS[3][3]))
            elif pid in (3, 4) and state.intermission_active and story_pos is None:
                triviacade_intermission.render_panel(matrix_surface, pid, rect, time.time())
            elif (pid in (5, 6) and state.intermission_active
                  and not (story_pos is not None and story_pos >= oz_story.CRESCENDO_AT)):
                # (2026-12-12: the story song's tornado takeover pulls the countdown for good)
                # Post-win intermission (2026-08-11): bottom panels show a
                # "NEXT GAME M:SS" countdown instead of their normal idle
                # content -- panels 3-4 keep cycling normally, music keeps
                # playing, only the mystery teaser is suppressed elsewhere
                # (drivers/mystery_band_engine.py).
                _render_intermission_countdown(pid, rect)
            else:
                _render_idle_cycle_panel(pid, rect, anim_t)

    _draw_tempo_flash(t)
    _draw_hot_track_flash(t)


def _render_mystery_top(t):
    """Panels 1+2 during the live "Who is this?" window (mystery_live,
    2026-09-16 reveal-timing rewrite): sparkly "Who is this?" while nothing
    on panels 3-6 has been revealed yet, settling to a solid "Is this:"
    once the cascade there starts. Stage timing from drivers/
    mystery_band_engine.py::reveal_stage(), shared with the marquee
    (drivers/wled_engine.py::_apply_mystery_marquee) so both stay in
    lockstep."""
    stage, _ = mystery_band_engine.reveal_stage(t)
    if stage == "sparkle":
        # Lightweight flicker -- jitters invert on/off frame to frame,
        # same "sparkle" idea as drivers/wled_engine.py's _twinkle() applied
        # to text instead of raw pixels; reads fine at 7px glyph height
        # without needing anything fancier.
        draw_marquee(matrix_surface, "mystery_teaser", "Who is this?", TOP_COMBINED,
                     align="center", invert=random.random() < 0.3)
    else:
        draw_marquee(matrix_surface, "mystery_is_this", "Is this:", TOP_COMBINED, align="center")


def _render_mystery_panels(t, anim_t):
    """Panels 3-6 during the live "Who is this?" window: blank through the
    sparkle/solid beats above, then reveal one answer option at a time
    (green/red/yellow/blue order, matching config.SIMON_HW_COLOR_ORDER) as
    drivers/mystery_band_engine.py::reveal_stage()'s cascade advances.
    Once all 4 are up -- naturally, by finishing the cascade, or because
    the round stopped being live/ungraded for any other reason -- hands off
    to the same _draw_answer_choice_panels() every other question type
    already uses for its selected/locked/graded looks."""
    stage, revealed = mystery_band_engine.reveal_stage(t)
    if stage in ("sparkle", "solid"):
        for pid in (3, 4, 5, 6):
            draw_marquee(matrix_surface, f"mystery_blank_{pid}", "", PANELS[pid])
    elif stage == "cascade":
        _draw_answer_choice_cascade(state.factoid_choices, revealed)
    else:  # "done" -- fully revealed (naturally, or the round's no longer live/ungraded)
        _draw_answer_choice_panels(
            state.factoid_choices, state.factoid_correct_index,
            state.quiz_selected_index, state.quiz_locked, anim_t,
        )


def _draw_answer_choice_cascade(choices, revealed):
    """Panels 3-6 progressive reveal: shows choices[i] for i < revealed,
    blank otherwise -- shared by the Mystery Band teaser's own longer
    cascade (_render_mystery_panels above) and every other Game Mode
    question's compressed cascade (_render_quiz_mode below, 2026-09-18),
    so both draw identically. Matrix hardware is monochrome red, so this
    can't show each option's own button color the way the marquee's
    theater-chase does (drivers/wled_engine.py::_apply_question_marquee())
    -- the color-coding half of this presentation style is marquee-only."""
    for i, pid in enumerate((3, 4, 5, 6)):
        key = f"answer_cascade_{i}"
        if i < revealed and i < len(choices):
            draw_marquee(matrix_surface, key, choices[i], PANELS[pid], align=_answer_text_align(choices[i]))
        else:
            draw_marquee(matrix_surface, key, "", PANELS[pid])


# panel_id -> which two leaderboard ranks (0-indexed within the current
# page) that panel shows, stacked as two 8px text rows.
_LEADERBOARD_PANEL_RANK_SLOTS = {3: (0, 1), 4: (4, 5), 5: (2, 3), 6: (6, 7)}

# panel_id -> "PRESS START" prompt split across all 4 panels so the space
# isn't just 4 copies of the same text.
_START_GAME_PANEL_WORD = {3: "TRIVA", 4: "NITE", 5: "SCAN", 6: "QR!"}


def _render_idle_cycle_panel(pid, rect, t):
    """DJ-mode fallback content for panels 3-6 when no higher-priority
    overlay is active: cycles START GAME prompt -> leaderboard -> dancing
    animations (drivers/idle_cycle_engine.py owns the phase timing; this
    just draws whatever the current phase says). Beta-Fix Feature Set
    items 1 (fill wasted idle space) and 4 (leaderboard)."""
    phase = state.idle_cycle_phase
    story_pos = oz_story.position()
    if story_pos is not None:
        if oz_story.fullscreen(story_pos):
            return   # the six-panel tornado was already drawn by the top-panel branch
        # Story song: the lower panels stay dark (the top line is the feature) apart
        # from the odd short vignette, drawn once per row across its two panels.
        if pid in (4, 6):
            v = oz_scene.render_lower(story_pos, time.time())
            if v is not None and oz_story.lower_row(v[1]) == (0 if pid == 4 else 1):
                matrix_surface.blit(v[0], (0, PANELS[pid][1]))
        return

    # Technical Dreams demo across panels 3-6: a "play it now" run takes
    # over any idle phase; a theme turn only plays in the dancing phase.
    now = time.time()
    if technical_dreams.running(now) and (technical_dreams.full_running(now) or phase == "dancing"):
        technical_dreams.render_demo_panel(matrix_surface, pid, rect, now)
        return

    if phase == "start_game":
        # One distinct word per panel, in reading order (2026-08-10 fix --
        # previously doubled the same word across panel pairs).
        draw_marquee(matrix_surface, f"idle_start_{pid}", _START_GAME_PANEL_WORD.get(pid, ""),
                     rect, align="center")
        return

    if phase == "leaderboard":
        ranked = idle_cycle_engine.ranked_players()
        page = state.idle_cycle_leaderboard_page
        page_start = page * config.IDLE_LEADERBOARD_PAGE_SIZE
        slot_a, slot_b = _LEADERBOARD_PANEL_RANK_SLOTS[pid]
        x0, y0, w, h = rect
        for slot, y in ((slot_a, y0), (slot_b, y0 + LINE_H)):
            overall_index = page_start + slot
            if overall_index >= len(ranked):
                continue
            p = ranked[overall_index]
            rank = overall_index + 1
            # "1-ABC" not "#1 ABC" -- shorter so it fits the 32px panel
            # width without triggering the marquee scroll (2026-08-10 fix).
            label = f"{rank}-{p['initials']}"
            draw_marquee(matrix_surface, f"idle_board_{pid}_{slot}", label, (x0, y, w, LINE_H))
        return

    if phase == "goal" and state.intermission_active:
        # Blank, same reason as the top-strip header in _render_dj_mode --
        # every score was just reset to 0 for the next game, so this
        # scorecard would show stale/wrong numbers during the break.
        return

    if phase == "goal":
        # GOAL PAGE scorecard: one player per panel-pair -- panels (3,4)
        # show the higher-ranked player of this page (name-dash / score),
        # panels (5,6) show the next one down. Top 4 players only, 2 per
        # page (config.IDLE_GOAL_PAGE_SIZE), header ("ROUND N" / win score)
        # drawn separately on the top-strip in _render_dj_mode.
        ranked = idle_cycle_engine.ranked_players()[:4]
        page = state.idle_cycle_goal_page
        page_start = page * config.IDLE_GOAL_PAGE_SIZE
        pair_index = 0 if pid in (3, 4) else 1
        player_index = page_start + pair_index
        if player_index < len(ranked):
            p = ranked[player_index]
            text = f"{p['initials']} -" if pid in (3, 5) else f"{p['score']}pt"
            draw_marquee(matrix_surface, f"idle_goal_{pid}", text, rect, align="center")
        return

    # "dancing" (or any unrecognized phase) -- today's existing behavior.
    render_panel_animation(matrix_surface, pid, rect, t)


def _render_intermission_stat(i, rect):
    """One two-line stat (headline over detail) from triviacade_intermission.stats_lines()."""
    lines = triviacade_intermission.stats_lines()
    if i >= len(lines):
        return
    x, y, w, h = rect
    head, detail = lines[i]
    draw_marquee(matrix_surface, f"intermission_stat_h{i}", head, (x, y, w, LINE_H), align="center")
    draw_marquee(matrix_surface, f"intermission_stat_d{i}", detail, (x, y + LINE_H, w, LINE_H), align="center")


def _render_intermission_countdown(pid, rect):
    """Post-win intermission (2026-08-11): panel 5 = "NEXT GAME" label
    (or "PAUSED" -- 2026-08-12, web remote Pause control), panel 6 = live
    M:SS countdown, frozen while paused instead of ticking down."""
    # Lazy import: drivers/win_sequence_engine.py imports drivers/
    # deck_orchestrator.py at its own top level, which lazily imports this
    # module back inside a function -- importing win_sequence_engine at
    # THIS module's top level would risk the same circularity.
    from drivers import win_sequence_engine
    if state.intermission_finishing:
        # Timer is up but the song is still playing: panels 5+6 read as one line pair.
        if pid == 5:
            x, y, w, h = PANELS[5]
            draw_marquee(matrix_surface, "intermission_finish_a", "NEXT GAME", (x, y, 64, LINE_H), align="center")
            draw_marquee(matrix_surface, "intermission_finish_b", "BEGINS AFTER THIS SONG",
                         (x, y + LINE_H, 64, LINE_H), align="center")
        return
    if pid == 5:
        label = "PAUSED" if state.intermission_paused else ("NEXT SHOW" if state.night_break else "NEXT GAME")
        draw_marquee(matrix_surface, "intermission_label", label, rect, align="center")
        return
    remaining = win_sequence_engine.get_intermission_remaining_seconds(time.time())
    minutes, seconds = divmod(int(remaining), 60)
    draw_marquee(matrix_surface, "intermission_countdown", f"{minutes}:{seconds:02d}", rect, align="center")


def _status_kind():
    """Whether panel 3 owes the room an indicator right now: "credit" if a
    Btn2 quiz fetch just timed out, else None (panel 3 just animates). The
    old star-on-success / cat-on-failure AI indicators were retired
    2026-10-13."""
    if state.coin_pop_flash_until and time.time() < state.coin_pop_flash_until:
        return "credit"
    return None


def _render_status_panel(rect, t, kind):
    """Panel 3 briefly shows a coin-pop when a Btn2 quiz fetch attempt has
    just failed ("out of credits")."""
    old_clip = matrix_surface.get_clip()
    matrix_surface.set_clip(pygame.Rect(rect))
    try:
        anim_coin_pop(matrix_surface, rect, t)
    finally:
        matrix_surface.set_clip(old_clip)


def _btn1_overlay_kind():
    """Which icon the Btn1-hold status overlay shows: dollar if Price Game
    is armed/in-progress for the current track, star if track questions are
    queued and ready, otherwise the red arrow (no questions -- still
    fetching, or AI exhausted)."""
    if state.price_game_pending or state.price_game_active:
        return "dollar"
    if state.track_question_queue:
        return "star"
    return "arrow"


def _render_btn1_status_overlay(rect, t):
    """Btn1 hold (Section: joystick remap + status overlays), panel 3: bold
    pulsing star/dollar/arrow reflecting whether track questions and/or
    Price Game are available for the current track. See
    inputs/gamepad.py::_process_btn1_hold()/_handle_btn1_release()."""
    kind = _btn1_overlay_kind()
    old_clip = matrix_surface.get_clip()
    matrix_surface.set_clip(pygame.Rect(rect))
    try:
        if kind == "dollar":
            anim_bold_dollar(matrix_surface, rect, t)
        elif kind == "star":
            anim_bold_star(matrix_surface, rect, t)
        else:
            anim_arrow_down(matrix_surface, rect, t)
    finally:
        matrix_surface.set_clip(old_clip)


def _render_swear_toggle_overlay(rect, t):
    """Btn3 held, panel 4: confirms the swear-tag flip that just happened on
    the last-played announcement clip -- "*#@!" if the press just tagged it,
    "a-ok" if it just untagged it. Same marquee text path as the volume/
    toggle overlays."""
    draw_marquee(matrix_surface, "btn3_swear_toggle", state.btn3_swear_toggle_text, rect, align="center")


def _branding_overlay_active(t):
    """Every BRANDING_OVERLAY_INTERVAL_SECONDS, for the first
    BRANDING_OVERLAY_DURATION_SECONDS of that window, the DJ branding string
    takes over the top strip (panels 1+2) in place of the artist/title
    display -- see _render_dj_branding_assembly."""
    if BRANDING_OVERLAY_INTERVAL_SECONDS <= 0:
        return False
    phase = t % BRANDING_OVERLAY_INTERVAL_SECONDS
    return phase < BRANDING_OVERLAY_DURATION_SECONDS


# ==========================================
# DJ BRANDING ASSEMBLY ANIMATION (top strip, panels 1+2)
# ==========================================
# Lightweight, hardware-friendly alternative to a physics/particle engine:
# each character gets a fixed target slot (its normal centered position in
# the combined 64x16 surface) and a random starting point just outside one
# of the surface's four edges, then linearly eases from start -> target over
# BRANDING_ASSEMBLY_DURATION_SECONDS. Once assembled it just holds in place
# (cheap: draw the same static positions every frame) for the rest of the
# BRANDING_OVERLAY_DURATION_SECONDS window, then _render_dj_mode cuts back to
# the normal artist/title display -- no fade-out pass needed.
_FLY_IN_MARGIN = 14

_branding_assembly_chars = []   # [{"char", "sx", "sy", "tx", "ty"}, ...]
_branding_assembly_text = None
_branding_assembly_cycle_id = None
_branding_assembly_cycle_start = 0.0


def _random_edge_start(x0, y0, w, h):
    """A random point just beyond one of the four edges of (x0, y0, w, h),
    so characters visibly fly in from top/bottom/left/right."""
    edge = random.choice(("top", "bottom", "left", "right"))
    if edge == "top":
        return random.uniform(x0, x0 + w), y0 - _FLY_IN_MARGIN
    if edge == "bottom":
        return random.uniform(x0, x0 + w), y0 + h + _FLY_IN_MARGIN
    if edge == "left":
        return x0 - _FLY_IN_MARGIN, random.uniform(y0, y0 + h)
    return x0 + w + _FLY_IN_MARGIN, random.uniform(y0, y0 + h)


def _deal_branding_assembly(text, rect):
    global _branding_assembly_chars
    x0, y0, w, h = rect
    total_w = text_width(text)
    target_x = x0 + max(0, (w - total_w) // 2)
    target_y = y0 + max(0, (h - GLYPH_HEIGHT) // 2)

    chars = []
    cx = target_x
    for ch in text:
        sx, sy = _random_edge_start(x0, y0, w, h)
        chars.append({"char": ch, "sx": sx, "sy": sy, "tx": cx, "ty": target_y})
        cx += char_width(ch) + GLYPH_GAP
    _branding_assembly_chars = chars


def _render_dj_branding_assembly(t):
    global _branding_assembly_text, _branding_assembly_cycle_id, _branding_assembly_cycle_start

    rect = TOP_COMBINED
    text = get_current_text()
    cycle_id = int(t // BRANDING_OVERLAY_INTERVAL_SECONDS)

    if cycle_id != _branding_assembly_cycle_id or text != _branding_assembly_text:
        _deal_branding_assembly(text, rect)
        _branding_assembly_cycle_id = cycle_id
        _branding_assembly_text = text
        _branding_assembly_cycle_start = cycle_id * BRANDING_OVERLAY_INTERVAL_SECONDS

    elapsed = t - _branding_assembly_cycle_start
    progress = 1.0
    if BRANDING_ASSEMBLY_DURATION_SECONDS > 0:
        progress = min(1.0, elapsed / BRANDING_ASSEMBLY_DURATION_SECONDS)
    eased = 1.0 - (1.0 - progress) ** 3  # ease-out cubic: fast approach, snappy settle

    old_clip = matrix_surface.get_clip()
    matrix_surface.set_clip(pygame.Rect(rect))
    try:
        for c in _branding_assembly_chars:
            x = c["sx"] + (c["tx"] - c["sx"]) * eased
            y = c["sy"] + (c["ty"] - c["sy"]) * eased
            draw_bitmap_text(matrix_surface, c["char"], int(round(x)), int(round(y)), color=RED_FULL)
    finally:
        matrix_surface.set_clip(old_clip)


def _render_price_banner(t):
    """70s/80s Price Game intro, phase 2: a temporary banner on the top
    strip (panels 1+2) while the bottom panels keep idle-animating."""
    decade = state.price_game_decade.upper()
    label = f"{decade} PRICE GAME!" if decade else "PRICE GAME!"
    draw_marquee(matrix_surface, "price_game_banner", label, TOP_COMBINED, align="center")
    for pid in (3, 4, 5, 6):
        render_panel_animation(matrix_surface, pid, PANELS[pid], t)


def _render_win_celebration(t):
    """drivers/win_sequence_engine.py's duck->applause->restore window
    (2026-08-12 fix): the top banner used to just go blank for this whole
    stretch, which read as the board having frozen or crashed right at the
    moment it should be the most exciting.

    2026-11-23 ("winning team is impossible to read on the fastest finger game"): a team name
    (up to 12 letters) + " WINS!" never fits 64px, so it scrolled AND flashed inverted at the same
    time. Now line 1 is "WINNER!" (blinking), line 2 the team name, steady -- it scrolls only when
    it is too wide, and never blinks. After a Fastest Finger round the bottom panels show its
    leaderboard instead of idle animation."""
    player = state.quiz_players.get(state.game_winner_player_id)
    initials = (player or {}).get("initials", "").strip()
    tx, ty, tw, th = TOP_COMBINED
    matrix_surface.fill(BLACK, TOP_COMBINED)
    blink_on = int(t / MYSTERY_REVEAL_BLINK_PERIOD_SECONDS) % 2 == 0
    if initials and text_width(f"{initials} WINS!") <= tw:
        draw_marquee(matrix_surface, "win_celebration_banner", f"{initials} WINS!", TOP_COMBINED,
                     align="center", invert=blink_on)
    else:
        draw_marquee(matrix_surface, "win_celebration_l1", "WINNER!", (tx, ty, tw, LINE_H),
                     align="center", scroll=False, invert=blink_on)
        if initials:
            draw_marquee(matrix_surface, "win_celebration_l2", initials, (tx, ty + LINE_H, tw, LINE_H),
                         align="center")
    if state.round_type == "fastest_finger" and state.medley_results:
        _draw_medley_rows(state.medley_results)
        return
    for pid in (3, 4, 5, 6):
        render_panel_animation(matrix_surface, pid, PANELS[pid], t)


def _draw_tempo_flash(t):
    """Btn5 tap-tempo visual feedback: a red outline on panels 3-6 that
    fades to 0 over TEMPO_FLASH_DECAY_SECONDS from the moment of the tap."""
    if not state.tempo_flash_at:
        return
    elapsed = t - state.tempo_flash_at
    if elapsed >= TEMPO_FLASH_DECAY_SECONDS:
        return
    intensity = 1.0 - (elapsed / TEMPO_FLASH_DECAY_SECONDS)
    color = tuple(int(c * intensity) for c in RED_FULL)
    for pid in (3, 4, 5, 6):
        x0, y0, w, h = PANELS[pid]
        pygame.draw.rect(matrix_surface, color, (x0, y0, w, h), 1)


def _draw_hot_track_flash(t):
    """Hot Track "trivia ready" confirmation (drivers/hot_track_engine.py):
    4 alternating phases of HOT_TRACK_FLASH_PHASE_SECONDS each -- reverse
    (solid bright fill) / normal (no-op, whatever's already drawn stands) /
    reverse / normal -- then self-clears. Same cumulative-phase-boundary
    style as drivers/lighting_engine.py::_song_intro_state(). Drawn
    unconditionally right after _draw_tempo_flash(t) (see call site) so it
    always composites on top regardless of what else panels 3-6 are showing
    that frame -- same guarantee _draw_tempo_flash relies on."""
    if not state.hot_track_flash_started_at:
        return
    elapsed = t - state.hot_track_flash_started_at
    phase = HOT_TRACK_FLASH_PHASE_SECONDS
    t1, t2, t3, t4 = phase, phase * 2, phase * 3, phase * 4
    if elapsed >= t4:
        state.hot_track_flash_started_at = 0.0
        return
    reverse = elapsed < t1 or t2 <= elapsed < t3
    if not reverse:
        return  # "normal" phase -- whatever's already drawn this frame stands
    for pid in (3, 4, 5, 6):
        x0, y0, w, h = PANELS[pid]
        pygame.draw.rect(matrix_surface, RED_FULL, (x0, y0, w, h))  # solid fill, not an outline


def _draw_volume_overlay(rect):
    x0, y0, w, h = rect
    vol = state.music_volume
    draw_marquee(matrix_surface, "vol_label", f"{vol}%", (x0, y0, w, LINE_H), align="center")

    bar_outline = (x0 + 2, y0 + 9, w - 4, 5)
    pygame.draw.rect(matrix_surface, RED_DIM, bar_outline, 1)
    inner_w = w - 6
    fill_w = int(inner_w * (vol / 100.0))
    if fill_w > 0:
        pygame.draw.rect(matrix_surface, RED_FULL, (x0 + 3, y0 + 10, fill_w, 3))


def _draw_countdown_bar(rect):
    """30s question-timeout bar (drivers/live_round_engine.py) -- same
    outline+fill pixel math as _draw_volume_overlay's bar, just thinner and
    without a numeric label (it lives in the freed-up strip under the
    question text, one pixel row)."""
    x0, y0, w, h = rect
    remaining = max(0.0, state.round_deadline_at - time.time())
    total = state.round_timeout_seconds or config.QUESTION_TIMEOUT_SECONDS   # this question's own clock (practice: 60 s)
    frac = min(1.0, remaining / total) if total > 0 else 0.0
    fill_w = int(w * frac)
    if fill_w > 0:
        pygame.draw.rect(matrix_surface, RED_FULL, (x0, y0, fill_w, h))


def _ensure_quiz_content():
    """Guards against rendering MODE_GAME with nothing actually loaded.

    2026-09-18 fix -- this used to fabricate a fake "test mode" question
    here (build_mock_question()) whenever state.factoid_question was found
    empty at render time, so "the select -> grade -> DMX/sound flow could
    still be tested end to end." Confirmed live via startup.log
    ("[QUIZ] No AI question loaded yet -- auto-loaded a TEST question...")
    that this can fire with ZERO operator interaction during an actual
    show: a Mystery Band reveal auto-advanced into Game Mode
    (inputs/gamepad.py::_maybe_advance_from_mystery_grade()) expecting a
    follow-up question about the same artist to already be queued, but it
    hadn't finished prefetching yet, leaving factoid_question briefly
    empty right as this function's per-frame check ran -- and the room
    saw "option a/b/c/d" instead of a real question until the operator
    pressed a panel button to grade it away.

    Never fabricate content during a live show. If there's genuinely
    nothing loaded, fall back to the exact same "nothing to show, return
    to DJ mode" path used when a track's real question queue is
    legitimately exhausted (_render_quiz_stats_or_return()) -- a missed
    follow-up question just means the room quietly gets DJ mode back for
    a beat, never a fake question."""
    if state.factoid_question:
        return
    _return_to_dj_mode("[QUIZ] No question loaded at render time -- returning to DJ mode instead of showing a placeholder.")


def _answer_text_align(text):
    """Numeric answers (Price Game prices like "$1,234"/"1234", release-year
    choices like "1985", etc., 2026-09-18) read better centered in their
    32px box than left-justified the way a word answer does -- word
    answers keep the normal left alignment (also draw_marquee's own
    default, so this only ever changes behavior for the numeric case)."""
    bare = text.replace("$", "").replace(",", "").strip()
    return "center" if bare and bare.isdigit() else "left"


def _draw_selected_panel(rect, key, text, scroll=True):
    """Selected-but-ungraded answer: dim red fill, black text. The matrix
    hardware is red-only, so "armed" is signalled by a dim (rather than
    bright) fill instead of a distinct hue."""
    draw_marquee(matrix_surface, key, text, rect, color=RED_DIM, invert=True, scroll=scroll,
                 align=_answer_text_align(text))


def _draw_winning_flash(rect, key, text, t, scroll=True, invert=True):
    """The graded-correct panel: brightly flashing red, pulsing at the
    same cadence as trigger_big_win()'s DMX pulse so the light and the
    panel read as one effect. Since the matrix can't show green, the win
    is made obvious by motion (pulsing) rather than color."""
    elapsed = t - state.quiz_graded_at
    cps = 4.0
    cycle_phase = (elapsed * cps) % 1.0
    saw = 1.0 - cycle_phase
    intensity = 0.35 + saw * 0.65
    color = tuple(int(c * intensity) for c in RED_FULL)
    draw_marquee(matrix_surface, key, text, rect, color=color, invert=invert, scroll=scroll,
                 align=_answer_text_align(text))


def _draw_correct_answer_flash_text(rect, key, text, t, scroll=True):
    """The correct-answer reveal after a WRONG pick (2026-09-18 redesign,
    replacing the old dim inverted block): steady 1Hz on/off blink of the
    answer text itself -- not inverted, so it reads as "here's the
    correct answer" rather than "this is selected" (the wrong pick right
    next to it stays a solid inverted block, so the two stay visually
    distinct). Blinks for as long as this branch keeps getting called
    (_render_quiz_mode's celebration_hold controls that window -- see its
    wrong-answer case), one full second on, one full second off, matching
    drivers/wled_engine.py's marquee blink for the same answer's panel so
    text and light blink in lockstep."""
    elapsed = t - state.quiz_graded_at
    if int(elapsed) % 2 == 0:
        draw_marquee(matrix_surface, key, text, rect, color=RED_FULL, scroll=scroll,
                     align=_answer_text_align(text))
    else:
        draw_marquee(matrix_surface, key, "", rect, align="center")


def _draw_demo_winner_hint(rect, key, text, t, scroll=True):
    """Demo/test mode only (state.quiz_is_test): blink a border around
    the actual correct answer before it's graded, so an operator can
    demo the select -> grade -> win flow clearly even when there's no
    real quiz question loaded (and therefore nothing to spoil)."""
    x0, y0, w, h = rect
    if int(t * 2.5) % 2 == 0:
        pygame.draw.rect(matrix_surface, RED_FULL, (x0, y0, w, h), 1)
    draw_marquee(matrix_surface, key, text, rect, scroll=scroll, align=_answer_text_align(text))


def _net_hold_after_answer():
    """The next queued question is waiting for the network (drivers/net_health_engine.py::holding) --
    same test as _render_quiz_stats_or_return()'s hold below."""
    return (state.factoid_category != "price_game" and bool(state.quiz_players) and has_next_queued_question()
            and net_health_engine.holding())


def _render_quiz_stats_or_return(t, elapsed, celebration_hold):
    """Called once the win/loss celebration window has elapsed. Used to
    show a "SCORE: X/Y" / "TRY AGAIN!" (or multiplayer "NICE ROUND!"
    scoreboard) stats page on panels 1+2 for QUIZ_STATS_HOLD_SECONDS first
    -- DISABLED for now (2026-09-18, see the commented-out block below):
    that stats page only ever drew on panels 1+2, but the surface-wide
    matrix_surface.fill(BLACK) at the top of _render_matrix_canvas_content()
    still clears panels 3-6 every frame regardless, so once this stats
    step took over from _render_solo_win_panel() (whose own window is just
    `celebration_hold` long), the correct-answer square's MATRIX text went
    blank while drivers/wled_engine.py's marquee kept right on chasing that
    same square in its own color -- an all-chase, no-text square that
    looked broken. Skipping straight to the advance-or-return step below
    keeps the answer square's chase+text alive for the whole post-grade
    window instead.
    (`celebration_hold` is whichever hold duration actually applied --
    QUIZ_CELEBRATION_HOLD_SECONDS normally, or the longer
    QUIZ_TF_CORRECTION_HOLD_SECONDS after a wrong True/False answer.) Then
    either auto-advances to the next pre-fetched question for this track
    (staying in GAME_MODE) or returns to DJ mode if none remain."""
    # stats_elapsed = elapsed - celebration_hold
    # if stats_elapsed < QUIZ_STATS_HOLD_SECONDS:
    #     tx, ty, tw, th = TOP_COMBINED
    #     line1_rect = (tx, ty, tw, LINE_H)
    #     line2_rect = (tx, ty + LINE_H, tw, LINE_H)
    #
    #     if state.quiz_players:
    #         # Multiplayer "NICE ROUND" scoreboard -- every signed-up
    #         # player's running score, not just this round's results (see
    #         # web/remote_server.py's /api/player/join for how players get
    #         # into state.quiz_players).
    #         correct_count = sum(1 for r in state.quiz_last_round_results if r["correct"])
    #         board = "  ".join(f"{p['initials']}:{p['score']}" for p in state.quiz_players.values())
    #         draw_marquee(matrix_surface, "quiz_stats1", "NICE ROUND!", line1_rect, align="center")
    #         draw_marquee(matrix_surface, "quiz_stats2", board or "NO SCORES YET", line2_rect)
    #     else:
    #         score_line = f"SCORE: {state.quiz_score_correct}/{state.quiz_score_total}"
    #         was_correct = state.quiz_selected_index == state.factoid_correct_index
    #         draw_marquee(matrix_surface, "quiz_stats1", score_line, line1_rect, align="center")
    #         draw_marquee(matrix_surface, "quiz_stats2",
    #                      "NICE ROUND!" if was_correct else "TRY AGAIN!", line2_rect, align="center")
    #     return

    # Price Game (Btn6, drivers/price_bank_engine.py) is a one-off bonus
    # round, never a segue into this track's normal trivia queue -- skip
    # the auto-advance check entirely so grading it always falls straight
    # through to the "back to DJ mode" cleanup below, even if this track
    # happens to have real pre-fetched trivia questions sitting queued.
    if (state.factoid_category != "price_game" and state.quiz_players and has_next_queued_question()
            and net_health_engine.holding()):
        return  # phones can't reach the game right now: the next question waits (answer stays up)
    if state.factoid_category != "price_game" and advance_to_next_queued_question():
        state.set_message("NEXT QUESTION", 1.0)
        print("[QUIZ] Auto-advancing to next pre-fetched question for this track -- staying in GAME_MODE.")
        return

    _return_to_dj_mode("[QUIZ] No more queued questions for this track -- auto-returning to DJ mode.")


def _return_to_dj_mode(log_message):
    """Shared "nothing to show, go back to DJ mode" cleanup -- used both
    when a track's real question queue is genuinely exhausted (above) and
    by _ensure_quiz_content() when it finds no real question loaded at all
    (2026-09-18 fix -- see that function's own docstring for why it no
    longer fabricates a placeholder question instead). Reset rule:
    Fixture 1 -> black (lighting_engine.py also forces this every frame in
    DJ mode; this just makes the intent explicit here)."""
    state.mode = state.MODE_DJ
    state.fixture1_mode = "off"
    state.quiz_locked = False
    state.quiz_selected_index = -1
    state.active_option = None
    state.game_active = False  # era-trivia scheduling: next question starts a fresh game
    # Confirmed cause of the reported double win/loss sound on the last
    # question of a track (2026-08-11 fix): quiz_locked resets to False
    # right above, but state.factoid_choices was never cleared -- on the
    # very next frame, drivers/live_round_engine.py's "active" check
    # (factoid_choices set AND not quiz_locked) saw this stale,
    # already-graded question as newly live again, and since its deadline
    # had already passed, immediately re-fired grade_quiz_selection()
    # (and its win/loss sound) a second time. Clearing these makes the
    # question genuinely gone, not just unlocked.
    state.factoid_choices = []
    state.factoid_question = ""
    state.round_deadline_at = 0.0
    state.set_message("MODE: DJ", 1.5)
    print(log_message)


def _render_solo_win_panel():
    """Solo (no registered players) round graded CORRECT or ended via
    TIMEOUT (2026-09-17, operator feedback: the normal win celebration --
    one of 4 panels pulsing -- didn't make it obvious to the room WHAT was
    actually chosen; generalized from a panel-button-correct-only trigger
    to every correct grade or timeout, right or wrong, 2026-09-18). Puts
    the correct answer's own text front and center on panels 1+2 instead of
    repeating the question (or, for a timeout, "Time's up!"). Panels 3-6:
    the correct answer's own square stays in place showing its answer text
    (2026-09-18 redesign -- drivers/wled_engine.py::update()'s matching
    condition runs that same panel's marquee segment as a chase in its own
    button color instead of blacking it out, so the room can see WHICH
    square it was, not just the bare text up top); the other three go dark.
    Lasts through the normal celebration_hold, same as any other win, then
    _render_quiz_stats_or_return() takes over as usual.

    Guard (2026-09-20, confirmed live crash): state.factoid_choices/
    state.factoid_correct_index can go stale between _render_quiz_mode()'s
    own snapshot and this call -- e.g. the Mystery Band post-grade handoff
    (inputs/gamepad.py::_maybe_advance_from_mystery_grade() ->
    end_mystery_after_grade()) leaves quiz_locked/round_timed_out set
    without guaranteeing factoid_choices still has a valid entry at
    factoid_correct_index. That produced an uncaught IndexError that took
    the whole show down mid-run. Falls back to the same "nothing to show"
    recovery _ensure_quiz_content() already uses instead of crashing."""
    choices = state.factoid_choices
    correct = state.factoid_correct_index
    if not choices or not (0 <= correct < len(choices)):
        _return_to_dj_mode(
            "[QUIZ] _render_solo_win_panel: factoid_choices/factoid_correct_index "
            "out of sync (stale post-grade state) -- returning to DJ mode instead of crashing.")
        return
    correct_text = choices[correct]
    draw_marquee(matrix_surface, "solo_panel_win_name", correct_text,
                 TOP_COMBINED, align="center")
    correct_pid = 3 + correct
    for pid in (3, 4, 5, 6):
        if pid == correct_pid:
            draw_marquee(matrix_surface, f"solo_panel_win_correct_{pid}", correct_text, PANELS[pid],
                         align=_answer_text_align(correct_text))
        else:
            draw_marquee(matrix_surface, f"solo_panel_win_blank_{pid}", "", PANELS[pid])


def _draw_truth_words(text, rect):
    """A False answer's truth on panels 5+6 (2026-12-13, operator): left-justified, plain (not bold) --
    centred text sat across the seam between the two panels and read as words split in half. One line
    if it fits, else wrapped onto two lines at word breaks, else the second line scrolls."""
    x0, y0, w, h = rect
    matrix_surface.fill(BLACK, rect)
    words = str(text).split()
    text = " ".join(words)
    if len(words) == 1 and text_width(text) <= w:
        draw_bitmap_text(matrix_surface, text, x0, y0 + (h - GLYPH_HEIGHT) // 2, clip_rect=rect)
        return
    # two words: one a line, so a short word stays inside panel 5 instead of straddling the seam
    line1, line2 = (words[0], words[1]) if len(words) == 2 else wrap_two_lines(text, w)
    if text_width(line1) <= w and text_width(line2) <= w:
        for k, line in enumerate((line1, line2)):
            draw_bitmap_text(matrix_surface, line, x0, y0 + 1 + k * (GLYPH_HEIGHT + 1), clip_rect=rect)
        return
    half = GLYPH_HEIGHT + 1
    draw_marquee(matrix_surface, "tf_short_l1", line1, (x0, y0, w, half))
    draw_marquee(matrix_surface, "tf_short_l2", line2, (x0, y0 + half, w, h - half))


def _draw_big_words(text, rect):
    """A False answer's truth (2026-12-04, operator): one or two words across panels 5+6 as big as they
    go -- double size (14 px tall) when it fits the 64 px row, else bold, a word per line, else scrolling."""
    x0, y0, w, h = rect
    matrix_surface.fill(BLACK, rect)
    tw = text_width(text)
    if tw * 2 <= w:
        small = pygame.Surface((tw, GLYPH_HEIGHT))
        small.fill(BLACK)
        draw_bitmap_text(small, text, 0, 0)
        big = pygame.transform.scale(small, (tw * 2, GLYPH_HEIGHT * 2))
        matrix_surface.blit(big, (x0 + (w - tw * 2) // 2, y0 + (h - GLYPH_HEIGHT * 2) // 2))
        return
    words = text.split()
    lines = words if len(words) == 2 else [text]
    if all(text_width(l) + 1 <= w for l in lines):
        top = y0 + (h - len(lines) * (GLYPH_HEIGHT + 1) + 1) // 2
        for k, line in enumerate(lines):
            lx = x0 + (w - text_width(line) - 1) // 2
            for dx in (0, 1):       # drawn twice, a pixel apart: bold
                draw_bitmap_text(matrix_surface, line, lx + dx, top + k * (GLYPH_HEIGHT + 1), clip_rect=rect)
        return
    draw_marquee(matrix_surface, "tf_short_scroll", text, rect, align="center")


def _render_quiz_mode(t):
    # Quiz content is loaded once, up front, by the Btn6 gate in
    # inputs/gamepad.py -- no per-frame fetching happens here anymore.
    #
    # is_true_false/show_correction are computed here, ahead of the hold-time
    # gate below, because the hold duration itself depends on them: the
    # correction reveal is scrolling marquee text (graphics/text_render.py)
    # that needs QUIZ_TF_CORRECTION_HOLD_SECONDS to actually finish a scroll
    # pass, not the much shorter QUIZ_CELEBRATION_HOLD_SECONDS every other
    # grade result uses (2026-08-09 fix -- the correction was getting cut off
    # before the room could read it, sometimes before it even finished its
    # first scroll pass).
    choices = state.factoid_choices
    correct = state.factoid_correct_index
    locked = state.quiz_locked
    sel = state.quiz_selected_index
    is_true_false = choices == ["True", "False"]
    show_correction = locked and is_true_false and correct == 1 and state.factoid_correction
    # The correction-length hold below is only right when the correction text
    # is actually what's on screen: a SOLO wrong pick. Multiplayer shows the
    # "Correct: names / Nobody got it" line and a solo correct pick shows the
    # answer panel -- neither shows the correction, but they used to hold for
    # its full scroll length anyway (median ~26s, up to ~36s on real
    # True/False questions), 2026-09-30 fix.
    correction_on_screen = show_correction and not state.quiz_players and sel != correct
    if state.round_timed_out:
        # 30s question timeout (drivers/live_round_engine.py): "Time's up!"
        # then correct-answer-only reveal, distinct (longer) hold than the
        # normal win/loss celebration.
        celebration_hold = config.TIMESUP_HOLD_SECONDS
    elif correction_on_screen:
        # 2026-09-18: timed to the correction text's own real scroll-pass
        # length (plus a 2s read buffer) instead of a flat guess -- a short
        # correction no longer holds the room needlessly long, and a long
        # one is never cut off mid-scroll. TOP_COMBINED's width is a fixed
        # constant, so this is safe to compute ahead of the later
        # `tx, ty, tw, th = TOP_COMBINED` unpack below.
        _, _, correction_tw, _ = TOP_COMBINED
        correction_line1, correction_line2 = wrap_two_lines(
            f"FALSE -- {state.factoid_correction}", correction_tw)
        celebration_hold = max(
            scroll_pass_duration(correction_line1, correction_tw),
            scroll_pass_duration(correction_line2, correction_tw),
        ) + 2.0
    elif locked and not state.quiz_players and sel != correct:
        # Single-player wrong answer (2026-09-18 redesign): held open long
        # enough for the correct answer's flashing-text/marquee-blink
        # reveal to finish its course. Multiplayer results (state.
        # quiz_players) use their own "who got it right" display instead
        # and keep the normal short hold.
        celebration_hold = QUIZ_WRONG_ANSWER_HOLD_SECONDS
    else:
        celebration_hold = QUIZ_CELEBRATION_HOLD_SECONDS
    if state.quiz_players:
        celebration_hold = max(celebration_hold, config.QUIZ_MULTI_RESULT_HOLD_SECONDS)

    if locked and not has_next_queued_question():
        # Last question: don't zip back to DJ mode -- give the room at least
        # QUIZ_LAST_ANSWER_HOLD_SECONDS to see the right answer.
        celebration_hold = max(celebration_hold, config.QUIZ_LAST_ANSWER_HOLD_SECONDS)

    if state.quiz_locked:
        elapsed = t - state.quiz_graded_at
        if state.quiz_skip_wait_requested:
            # Manual backup skip (2026-09-18, drivers/simon_engine.py::
            # poll_hardware()): a panel press during ANY post-grade wait --
            # celebration hold, correction-text hold, or the stats page --
            # jumps straight past whatever's left of it. Added after a
            # True/False question whose correct answer was False but never
            # got a correction string back held on a bare "FALSE" for the
            # celebration_hold branch's full duration with nothing
            # explaining why, and no way for the operator to move on short
            # of waiting it out. Forcing elapsed comfortably past BOTH the
            # celebration hold and the stats-page hold below skips directly
            # to _render_quiz_stats_or_return()'s advance-or-return step,
            # exactly what the auto-advance would have done anyway.
            state.quiz_skip_wait_requested = False
            elapsed = celebration_hold + QUIZ_STATS_HOLD_SECONDS + 1.0
        if elapsed >= celebration_hold and not _net_hold_after_answer():
            _render_quiz_stats_or_return(t, elapsed, celebration_hold)
            return
        # (2026-12-07) Network hold: the next question waits for the phones -- the graded answer stays
        # drawn below. It used to return without drawing, so the panels went blank but for the warning.
        if not state.quiz_players and (sel == correct or state.round_timed_out):
            # Follow-up question graded CORRECT (any path -- panel button,
            # joystick, or a timeout that happened to land on the right
            # pick) or ended via TIMEOUT at all, right or wrong (2026-09-18,
            # generalized from a panel-button-correct-only flag): skip the
            # normal "Time's up!" + question / correction-text top display
            # below entirely and go straight to the same clear-the-lower-
            # panels, chase-the-top-strip reveal the Mystery Band identify
            # question's own win already uses -- puts the correct answer's
            # own text front and center instead of a timeout leaving the
            # room to read "Time's up!" with no answer up top, or a
            # wordy correction explanation crowding out a plain win.
            # Multiplayer keeps its own "CORRECT: <names>"/timeout display
            # instead (excluded here via `not state.quiz_players`).
            _render_solo_win_panel()
            return

    _ensure_quiz_content()
    if state.mode != state.MODE_GAME:
        # _ensure_quiz_content() just bailed to DJ mode (nothing was
        # actually loaded) -- choices/locked/etc. above were snapshotted
        # before that call and are now stale (state.factoid_choices was
        # just cleared too), so stop here rather than rendering quiz
        # content for a mode we're no longer in. Next frame's top-level
        # dispatch (_render_matrix_canvas_content()) picks up _render_dj_mode()
        # on its own -- no further action needed here.
        return

    tx, ty, tw, th = TOP_COMBINED
    is_correct_grade = locked and sel == correct

    # Multiplayer "who got it right" -- once graded, replaces the question/
    # correction text with the names of every player whose locked-in answer
    # was correct (state.quiz_last_round_results, set by
    # inputs/gamepad.py::_grade_multiplayer_round()). Falls through to the
    # normal single-player question/correction display the rest of the
    # time, and whenever nobody's signed up.
    if locked and state.round_timed_out:
        # 30s timeout: "Time's up!" takes priority over the normal
        # correction/correct-names display, then falls through to the
        # existing hold-and-advance flow via celebration_hold above.
        draw_marquee(matrix_surface, "quiz_timesup", "Time's up!", (tx, ty, tw, LINE_H), align="center")
        q_line1, _ = wrap_two_lines(state.factoid_question, tw)
        draw_marquee(matrix_surface, "quiz_timesup_q", q_line1, (tx, ty + LINE_H, tw, LINE_H))
    elif locked and state.quiz_players:
        # Sentence case, centred both ways in the top strip (2026-10-19): one
        # line when it fits, else "Correct:" over the initials.
        correct_names = [r["initials"] for r in state.quiz_last_round_results if r["correct"]]
        line = ("Correct: " + ", ".join(correct_names)) if correct_names else "No winners"
        if text_width(line) <= tw:
            draw_marquee(matrix_surface, "quiz_correct_names", line, TOP_COMBINED, align="center")
        else:
            draw_marquee(matrix_surface, "quiz_correct_label", "Correct:", (tx, ty, tw, LINE_H), align="center")
            draw_marquee(matrix_surface, "quiz_correct_names", ", ".join(correct_names),
                         (tx, ty + LINE_H, tw, LINE_H), align="center")
    elif show_correction:
        line1, line2 = wrap_two_lines(f"FALSE -- {state.factoid_correction}", tw)
        draw_marquee(matrix_surface, "quiz_correction1", line1, (tx, ty, tw, LINE_H))
        draw_marquee(matrix_surface, "quiz_correction2", line2, (tx, ty + LINE_H, tw, LINE_H))
    elif not locked:
        # Question still live: two slightly-shortened text rows (7px each,
        # matching GLYPH_HEIGHT so no legibility is lost), a blank pixel row,
        # then the 30s countdown bar as a single pixel row along the bottom
        # of the top banner (2026-10-19: was 2px, no gap).
        row_h = LINE_H - 1
        if state.factoid_category == "practice":
            # Practice question (2026-12-03, operator): short wording on panel 1 (config.PRACTICE_PANEL_LINES
            # -- "fever?" is 33 px, so its "?" may overhang panel 2 by a pixel) and a chomping Pac-Man on
            # panel 2, an extra-obvious hint for "Pac Man". Phones keep the full question.
            _draw_pacman(PANELS[2], t, th - 1)
            for i, line in enumerate(config.PRACTICE_PANEL_LINES[:2]):
                draw_bitmap_text(matrix_surface, line, tx, ty + i * row_h,
                                 clip_rect=(tx, ty + i * row_h, PANELS[1][2] + 2, row_h))
        else:
            line1, line2 = _quiz_banner_lines(tw)
            no_scroll = _is_price_question()
            draw_marquee(matrix_surface, "quiz_q1", line1, (tx, ty, tw, row_h), scroll=not no_scroll)
            draw_marquee(matrix_surface, "quiz_q2", line2, (tx, ty + row_h, tw, row_h), scroll=not no_scroll)
        _draw_countdown_bar((tx, ty + th - 1, tw, 1))
    else:
        line1, line2 = _quiz_banner_lines(tw)
        no_scroll = _is_price_question()
        draw_marquee(matrix_surface, "quiz_q1", line1, (tx, ty, tw, LINE_H), scroll=not no_scroll)
        draw_marquee(matrix_surface, "quiz_q2", line2, (tx, ty + LINE_H, tw, LINE_H), scroll=not no_scroll)

    tf_short = (state.factoid_correction_short if locked and is_true_false and correct == 1
                and (state.round_timed_out or state.quiz_players) else "")
    if locked and (state.round_timed_out or state.quiz_players):
        # Distractors dropped -- only the correct answer is revealed. Phone
        # players too (2026-10-19): the top strip names who got it, and this
        # panel is the one drivers/wled_engine.py lights in its button colour.
        reveal_choices = _price_fit_choices(choices)
        for i, pid in enumerate((3, 4, 5, 6)):
            rect = PANELS[pid]
            key = f"quiz_choice_{i}"
            if tf_short and pid in (5, 6):
                continue            # panels 5+6: the truth in a word or two, big (below)
            if i == correct and i < len(choices):
                # Multiplayer shows the answer as normal text (inverted lights
                # the whole panel and drains the battery); solo keeps the block.
                multi = bool(state.quiz_players)
                draw_marquee(matrix_surface, key, reveal_choices[i], rect,
                            color=RED_FULL if multi else RED_DIM, invert=not multi,
                            scroll=not _is_price_question(), align=_answer_text_align(reveal_choices[i]))
            else:
                draw_marquee(matrix_surface, key, "", rect)
        if tf_short:
            _draw_truth_words(tf_short, (PANELS[5][0], PANELS[5][1], PANEL_W * 2, PANEL_H))
    else:
        # Compressed per-option cascade (2026-09-18) -- same presentation
        # style the Mystery Band teaser already uses (_render_mystery_panels
        # above, via the shared _draw_answer_choice_cascade() helper), now
        # applied to every Game Mode question, not just the once-per-song
        # mystery reveal. Only while the round is still live and unlocked --
        # a locked/graded round always shows the full selected/correct/wrong
        # look immediately, never a cascade (nothing to build suspense
        # toward once it's already been answered).
        revealed = None if locked else question_reveal_count(t)
        if revealed is not None and revealed < len(choices):
            _draw_answer_choice_cascade(choices, revealed)
        else:
            _draw_answer_choice_panels(choices, correct, sel, locked, t)


def _draw_pacman(rect, t, height):
    """A chomping Pac-Man crossing `rect` left to right, eating a row of dots (practice question,
    2026-12-03). 1-bit like everything on the panels; `height` = rows to use (the countdown bar has the
    bottom one)."""
    x0, y0, w, _ = rect
    r = 6                                   # 13 px across
    cy = y0 + height // 2
    travel = w + r
    period = 2.6                            # seconds per crossing
    cx = x0 - r // 2 + int(((t % period) / period) * travel)
    mouth = abs(math.sin(t * math.pi * 4)) * 0.8   # radians, half-angle: open/close 4x a second
    clip = pygame.Rect(x0, y0, w, height)
    for dx in range(4, w, 6):               # the dots he hasn't eaten yet on this crossing
        px = x0 + dx
        if px > cx + 1:
            for ox, oy in ((0, 0), (1, 0), (0, 1), (1, 1)):
                if clip.collidepoint(px + ox, cy + oy - 1):
                    matrix_surface.set_at((px + ox, cy + oy - 1), RED_FULL)
    for yy in range(-r, r + 1):
        for xx in range(-r, r + 1):
            if xx * xx + yy * yy > r * r + r:
                continue
            if xx > 0 and abs(math.atan2(yy, xx)) < mouth:
                continue                    # the open mouth (facing right)
            if (xx, yy) in ((0, -3), (1, -3)):
                continue                    # his eye
            p = (cx + xx, cy + yy)
            if clip.collidepoint(p):
                matrix_surface.set_at(p, RED_FULL)


def _is_price_question():
    return state.factoid_category == "price_game" and bool(state.price_game_item)


def _price_fit_choices(choices):
    """Price Game only: the four price panels share ONE presentation --
    either every one shows its "$" or none of them do (2026-08-12 rewrite,
    now symmetric in both directions).

    Normalizes every choice down to its bare digits first (regardless of
    whether the stored string already had a "$" -- the AI-fetch path
    doesn't always add one even when asked, which used to just show up on
    the board as a dollar-sign-less price with plenty of room to spare, e.g.
    "8"/"10"/"12"/"18" instead of "$8"/"$10"/"$12"/"$18"), then adds "$"
    back to ALL FOUR only if every one of them still fits the 32px panel
    with it on. If even one wouldn't fit with a "$" (e.g. a genuine 5-digit
    price is 33px wide and would hard-truncate a digit, as reported live on
    a 2011 new-car question), all four stay bare instead -- these are read
    as a set, so one panel reading "$298" next to another reading "29850"
    is worse than four clean, consistently-formatted numbers either way.

    Render-time only, deliberately: state.factoid_choices keeps whatever
    the source (CSV bank/AI fetch) actually produced, so phone clients
    (web/remote_server.py's player_question, which has room to spare) are
    unaffected."""
    if not _is_price_question() or not choices:
        return choices
    box_width = PANELS[3][2]
    # No thousands commas on the panels (2026-11-23: "$25,000" -> "$25000"): a comma costs pixels the
    # digits need. Phones keep them.
    bare = [(c[1:] if c.startswith("$") else c).replace(",", "") for c in choices]
    with_dollar = [f"${b}" for b in bare]
    if all(text_width(c) <= box_width for c in with_dollar):
        return with_dollar
    return bare


def _quiz_banner_lines(box_width):
    """The two banner rows above the answer panels.

    Price Game gets a purpose-built layout -- the abbreviated item on line 1
    ("Doz. Eggs") and the when-line on line 2 ("in 1984?") -- instead of
    word-wrapping the full question sentence. "How much was a dozen eggs in
    1984?" simply doesn't fit 64px in two rows, so it used to scroll, and a
    scrolling prompt is hard to read against a 30s clock. Every other
    question type keeps the normal wrap."""
    if _is_price_question():
        return state.price_game_item, state.price_game_when

    question_text = state.factoid_question
    if state.quiz_is_test:
        question_text = "[test] " + question_text
    return wrap_two_lines(question_text, box_width)


def _draw_answer_choice_panels(choices, correct, sel, locked, t):
    """Draws the 4 answer-choice boxes on panels 3-6: dim-selected /
    bright-locked / winner-flash visuals. Factored out of _render_quiz_mode
    so the Mystery Band teaser-answering window (panels 3-6 flip to answer
    options the instant someone answers, Beta-Fix Feature Set item 2) can
    reuse the exact same rendering rather than duplicating it."""
    is_correct_grade = locked and sel == correct
    # Price Game answers are price strings that need to be compared against
    # each other at a glance -- a scrolling one is both hard to read and
    # hard to compare, so these truncate instead. _price_fit_choices() is
    # what keeps that truncation from ever eating a digit: it drops the
    # "$" from all four first, which is always enough to fit.
    scroll = not _is_price_question()
    choices = _price_fit_choices(choices)
    for i, pid in enumerate((3, 4, 5, 6)):
        rect = PANELS[pid]
        key = f"quiz_choice_{i}"

        if i >= len(choices):
            # True/False (and any other <4-choice question) leaves these
            # panels genuinely blank rather than showing filler dashes.
            draw_marquee(matrix_surface, key, "", rect, align="center")
            continue

        text = choices[i]

        if locked and state.quiz_players:
            # Multiplayer: no single operator selection to highlight (each
            # player picked independently), and only the correct answer
            # gets called out (2026-08-09) -- the other three render plain,
            # same as the live/ungraded look, rather than a dim "reveal"
            # that implied something about them specifically.
            if i == correct:
                # Normal (lit text, not a lit box): an inverted block lights
                # most of the panel and drains the battery (2026-10-20).
                _draw_winning_flash(rect, key, text, t, scroll=scroll, invert=False)
            else:
                draw_marquee(matrix_surface, key, text, rect, scroll=scroll, align=_answer_text_align(text))
            continue

        if locked and is_correct_grade and i == sel:
            # The winning box: brightly pulsing red, ding + pulsing DMX
            # already fired by grade_quiz_selection() -> trigger_big_win().
            # The pulse (not a color change) is what makes it obvious.
            _draw_winning_flash(rect, key, text, t, scroll=scroll)
        elif locked and is_correct_grade:
            # The other three boxes celebrate the win, dim and static so
            # the pulsing winner still stands out.
            draw_marquee(matrix_surface, key, "winner!", rect, color=RED_DIM, invert=True, align="center")
        elif locked and i == sel:
            # Wrong answer selected -- steady bright red (not pulsing,
            # to stay visually distinct from the winning flash).
            draw_marquee(matrix_surface, key, text, rect, color=RED_FULL, invert=True, scroll=scroll,
                         align=_answer_text_align(text))
        elif locked and i == correct:
            # Reveal the correct answer as blinking (non-inverted) text --
            # the wrong pick (above) stays a solid inverted block so the
            # two read as clearly different things.
            _draw_correct_answer_flash_text(rect, key, text, t, scroll=scroll)
        elif locked:
            # Wrong-answer grade, and this panel is neither the pick nor
            # the correct answer -- blank it entirely (2026-09-18) so only
            # the reversed wrong pick and the blinking correct answer draw
            # the eye, instead of leaving these two just sitting there in
            # plain text looking like live, undecided options.
            draw_marquee(matrix_surface, key, "", rect, align="center")
        elif not locked and i == sel:
            _draw_selected_panel(rect, key, text, scroll=scroll)
        elif not locked and i == correct and state.quiz_is_test:
            # Demo mode: no real quiz is loaded, so it's fine (and
            # helpful for demoing the flow) to hint the winning square.
            _draw_demo_winner_hint(rect, key, text, t, scroll=scroll)
        else:
            draw_marquee(matrix_surface, key, text, rect, scroll=scroll, align=_answer_text_align(text))


def _si_gap_split(x, y, w, h):
    """Splits one Space Invaders sprite rect into the pieces actually drawn,
    compensating for the row-2/3 physical panel-seam gap (SI_ROW23_GAP_PX,
    config.py) -- see that constant's comment for the full why. Row 1
    (y < PANEL_H) and rects that don't cross the x=PANEL_W seam pass
    through unchanged as a single piece. A rect is classified by its top
    edge only (sprites here are all a few px tall, never straddle a row
    boundary in practice) -- fine for a cosmetic Easter-egg effect."""
    if SI_ROW23_GAP_PX <= 0 or y < PANEL_H or w <= 0:
        return [(x, y, w, h)]

    seam = PANEL_W
    pieces = []
    left_w = max(0, min(x + w, seam) - x)
    if left_w > 0:
        pieces.append((x, y, left_w, h))
    right_x = max(x, seam)
    right_w = (x + w) - right_x
    if right_w > 0:
        pieces.append((right_x - SI_ROW23_GAP_PX, y, right_w, h))
    return pieces


def _si_draw_rect(color, rect, width=0):
    x, y, w, h = rect
    for px, py, pw, ph in _si_gap_split(x, y, w, h):
        pygame.draw.rect(matrix_surface, color, (px, py, pw, ph), width)


def _render_space_invaders(t):
    """Space Invaders mini-game (DJ-mode Btn1+Btn3 combo Easter egg): draws
    the cannon, invader formation, in-flight bullets, and brief explosion
    flashes straight from drivers/space_invaders_engine.py's state.si_*
    fields -- the engine owns all simulation, this only paints the current
    snapshot. Spans the full matrix canvas rather than a single panel (see
    config.py's SPACE INVADERS section for why). Every draw goes through
    _si_draw_rect() rather than pygame.draw.rect() directly so the row-2/3
    panel-seam gap compensation applies uniformly."""
    player_top_y = MATRIX_HEIGHT - SI_PLAYER_Y_FROM_BOTTOM - SI_PLAYER_HEIGHT
    _si_draw_rect(RED_FULL, (int(round(state.si_player_x)), player_top_y, SI_PLAYER_WIDTH, SI_PLAYER_HEIGHT))

    for inv in state.si_invaders:
        if not inv["alive"]:
            continue
        _si_draw_rect(RED_FULL, (int(round(inv["x"])), int(round(inv["y"])), SI_INVADER_SIZE, SI_INVADER_SIZE))

    for b in state.si_bullets:
        _si_draw_rect(RED_FULL, (int(round(b["x"])), int(round(b["y"])), 1, 2))

    for e in state.si_explosions:
        _si_draw_rect(
            RED_DIM,
            (int(round(e["x"])) - 1, int(round(e["y"])) - 1, SI_INVADER_SIZE + 2, SI_INVADER_SIZE + 2),
            1,
        )


_SIMON_PANEL_IDS = (3, 4, 5, 6)


def _si_text(text, x, y, rect, invert=False, bold=False):
    """5x7 text, bold = drawn twice a pixel apart."""
    for dx in ((0, 1) if bold else (0,)):
        draw_bitmap_text(matrix_surface, text, x + dx, y, invert=invert, clip_rect=rect)


def _si_big(text, rect, x_shift=0, invert=False):
    """Double-size (14 px) text centred in a 16-px row; invert = black letters on a lit row."""
    x0, y0, w, h = rect
    tw = text_width(text)
    small = pygame.Surface((max(1, tw), GLYPH_HEIGHT))
    small.fill(BLACK)
    draw_bitmap_text(small, text, 0, 0)
    big = pygame.transform.scale(small, (tw * 2, GLYPH_HEIGHT * 2))
    if invert:
        pygame.draw.rect(matrix_surface, RED_FULL, rect)
        mask = pygame.mask.from_threshold(big, RED_FULL, (1, 255, 255, 255))
        big = mask.to_surface(setcolor=BLACK, unsetcolor=RED_FULL)
    prev = matrix_surface.get_clip()
    matrix_surface.set_clip(rect)
    matrix_surface.blit(big, (x0 + (w - tw * 2) // 2 + x_shift, y0 + (h - GLYPH_HEIGHT * 2) // 2))
    matrix_surface.set_clip(prev)


def _si_word(word, rect, el_in, x_shift=0, invert=False):
    """One sung word in a 16-px row as big as it goes: double size, else bold, else tight.
    It lands with a 60 ms flash of the whole row (the "pop")."""
    x0, y0, w, h = rect
    pop = el_in < 0.06
    if text_width(word) * 2 <= w - 2:
        _si_big(word, rect, x_shift, invert=invert or pop)
        return
    if pop or invert:
        pygame.draw.rect(matrix_surface, RED_FULL, rect)
    bold = text_width(word) + 1 <= w          # CHALLENGING (65 px) loses its last column, not bold
    tw = text_width(word) + (1 if bold else 0)
    _si_text(word, x0 + max(0, (w - tw) // 2) + x_shift, y0 + (h - GLYPH_HEIGHT) // 2, rect,
             invert=pop or invert, bold=bold)


def _si_bulbs(rect, t, step=2):
    """A chasing bulb border round a row -- the marquee-sign look for the placard lines."""
    x0, y0, w, h = rect
    ph = int(t * 12)
    pts = [(x, y0) for x in range(x0, x0 + w)] + [(x0 + w - 1, y) for y in range(y0 + 1, y0 + h)] + \
          [(x, y0 + h - 1) for x in range(x0 + w - 2, x0 - 1, -1)] + [(x0, y) for y in range(y0 + h - 2, y0, -1)]
    for k, (x, y) in enumerate(pts):
        if (k // step + ph) % 3 != 0 and k % step == 0:
            matrix_surface.set_at((x, y), RED_FULL)


def _si_curtains(frac):
    """Stage curtains over the whole board: frac 1 = closed, 0 = open. Fold stripes every other column."""
    if frac <= 0:
        return
    half = int(round(MATRIX_WIDTH / 2 * min(1.0, frac)))
    for x in list(range(0, half)) + list(range(MATRIX_WIDTH - half, MATRIX_WIDTH)):
        col = RED_FULL if x % 3 else BLACK
        pygame.draw.line(matrix_surface, col, (x, 0), (x, MATRIX_HEIGHT - 1))


def _simon_show_on():
    from drivers import simon_intro_show
    return simon_intro_show.available()


def _render_pitch_demo(t):
    """Pitch Demo: dark until 8 s; "TRIVIACADE!" then "TRIVIA NITE." scroll big across all three rows
    (each row a beat behind the one above); TRIVIA / NITE. held during the sweep; a small sign under the
    host's line; the slam blinks the whole board; then the TRIVIACADE logo."""
    from drivers import pitch_demo as pd
    if pd._mode == "video":
        _render_video_clip(t)   # a video clip (drivers/video_clips.py, 2026-12-17)
        return
    e = pd.el(t)
    rows = [(0, PANELS[p][1], 64, 16) for p in (1, 3, 5)]
    if pd.slam(t):
        if int((t - pd._slam_at) * 10) % 2 == 0:
            matrix_surface.fill(RED_FULL)
        return
    if e < pd.T_PANELS:
        return
    if e < pd.T_SWEEP:
        first = e < pd.T_MSG2
        text = "TRIVIACADE!" if first else "TRIVIA NITE."
        start, span = (pd.T_PANELS, pd.T_MSG2 - pd.T_PANELS) if first else (pd.T_MSG2, pd.T_SWEEP - pd.T_MSG2)
        tw = text_width(text) * 2
        for k, rect in enumerate(rows):
            frac = max(0.0, min(1.0, (e - start - k * 0.12) / (span - 0.3)))
            x = int(64 - frac * (64 + tw))
            _si_big(text, rect, x_shift=x - (64 - tw) // 2)
        return
    if e < pd.T_HOST:
        since_bar = ((e - pd.GRID0) / pd.BEAT % 4) * pd.BEAT     # pops on every bar of the song
        _si_word("TRIVIA", rows[0], since_bar)
        _si_word("NITE.", rows[1], since_bar)
        _si_bulbs(rows[2], t)
        _si_text("TRIVIACADE", 2, rows[2][1] + 4, rows[2])
        return
    if e < pd.T_LOGO:
        _si_text("TRIVIACADE", 2, rows[1][1] + 4, rows[1])
        return
    _si_bulbs(rows[0], t)
    _si_text("TRIVIACADE", 2, rows[0][1] + 4, rows[0])
    _si_word("TRIVIA", rows[1], 1.0)
    _si_word("NITE!", rows[2], 1.0)


def _vc_big(text, rect, invert=False):
    """Double-height text filling a 16-px row: double width when it fits, else tall letters at normal
    width (letters a pixel closer if needed), squeezed only as a last resort."""
    from graphics.text_render import char_width
    x0, y0, w, h = rect
    tw = text_width(text)
    if tw * 2 <= w - 2:
        _si_big(text, rect, invert=invert)
        return
    if tw * 2 <= (w - 2) * 1.15:
        # a touch too wide for double size (NEVER! is 70 px): squeeze it into the row
        small = pygame.Surface((tw, GLYPH_HEIGHT))
        small.fill(BLACK)
        draw_bitmap_text(small, text, 0, 0)
        big = pygame.transform.scale(small, (w - 2, GLYPH_HEIGHT * 2))
        _vc_blit_big(big, rect, w - 2, invert)
        return
    tight = tw > w - 2
    tt = sum(char_width(c) for c in text) if tight else tw
    small = pygame.Surface((max(1, tt), GLYPH_HEIGHT))
    small.fill(BLACK)
    if tight:
        _vc_tight(small, text, 0, 0)
    else:
        draw_bitmap_text(small, text, 0, 0)
    bw = min(tt, w - 2)
    _vc_blit_big(pygame.transform.scale(small, (bw, GLYPH_HEIGHT * 2)), rect, bw, invert)


def _vc_blit_big(big, rect, bw, invert):
    x0, y0, w, h = rect
    if invert:
        pygame.draw.rect(matrix_surface, RED_FULL, rect)
        mask = pygame.mask.from_threshold(big, RED_FULL, (1, 255, 255, 255))
        big = mask.to_surface(setcolor=BLACK, unsetcolor=RED_FULL)
    prev = matrix_surface.get_clip()
    matrix_surface.set_clip(rect)
    matrix_surface.blit(big, (x0 + (w - bw) // 2, y0 + (h - GLYPH_HEIGHT * 2) // 2))
    matrix_surface.set_clip(prev)


def _vc_invert(rect):
    """Light a panel and knock its text out in black (the right answer, as in the show)."""
    sub = matrix_surface.subsurface(pygame.Rect(rect)).copy()
    mask = pygame.mask.from_threshold(sub, RED_FULL, (1, 255, 255, 255))
    pygame.draw.rect(matrix_surface, RED_FULL, rect)
    matrix_surface.blit(mask.to_surface(setcolor=BLACK, unsetcolor=None), rect[:2])


def _vc_line(key, text, rect, invert=False):
    """One row of text as big as it goes: double size, else one 8-px line centred, else two lines (the
    last resort a scroll)."""
    if text_width(text) * 2 <= rect[2] - 2:
        _si_big(text, rect, invert=invert)
        return
    if text_width(text) > rect[2]:
        l1, l2 = wrap_two_lines(text, rect[2])
        if l2 and text_width(l1) <= rect[2] and text_width(l2) <= rect[2]:
            _vc_two(key, l1, l2, rect)
            return
    draw_marquee(matrix_surface, key, text, rect, invert=invert, align="center")


def _vc_tight(surface, text, x, y, clip=None):
    """Text with no gap between letters (spaces keep their width) -- the video clips' long lines."""
    from graphics.text_render import char_width
    for ch in text:
        draw_bitmap_text(surface, ch, x, y, clip_rect=clip)
        x += char_width(ch)


def _vc_fit_line(text, rect, key=None, margin=0, squeeze=1.08):
    """One 8-px line centred in rect, as readable as it fits: normal spacing, else letters a pixel
    closer, else that squeezed a little (up to `squeeze`), else scrolling (with a key). margin = pixels
    kept clear each side (the answer panels, so neighbours don't run together)."""
    from graphics.text_render import char_width
    x0, y0, w, h = rect
    yy = y0 + max(0, (h - GLYPH_HEIGHT) // 2)
    room = w - 2 * margin
    tw = text_width(text)
    if tw <= room:
        draw_bitmap_text(matrix_surface, text, x0 + (w - tw) // 2, yy, clip_rect=rect)
        return
    tt = sum(char_width(c) for c in text)
    if tt <= room:
        _vc_tight(matrix_surface, text, x0 + (w - tt) // 2, yy, clip=rect)
        return
    if h >= 2 * LINE_H and " " in text:
        # a 16-px answer panel: two words on two lines (Beach / Boys)
        cut = text.rindex(" ") if text.count(" ") == 1 else len(text) // 2
        cut = text.rfind(" ", 0, cut + 1) if " " in text[:cut + 1] else text.index(" ")
        l1, l2 = text[:cut], text[cut + 1:]
        if max(sum(char_width(c) for c in l) for l in (l1, l2)) <= room:
            _vc_fit_line(l1, (x0, y0, w, LINE_H), None, margin, 1.0)
            _vc_fit_line(l2, (x0, y0 + LINE_H, w, LINE_H), None, margin, 1.0)
            return
    if tt > room * squeeze:
        draw_marquee(matrix_surface, key or f"vc_{text}", text, rect, align="center")
        return
    small = pygame.Surface((tt, GLYPH_HEIGHT))
    small.fill(BLACK)
    _vc_tight(small, text, 0, 0)
    prev = matrix_surface.get_clip()
    matrix_surface.set_clip(rect)
    matrix_surface.blit(pygame.transform.scale(small, (room, GLYPH_HEIGHT)), (x0 + margin, yy))
    matrix_surface.set_clip(prev)


def _vc_two(key, l1, l2, rect):
    x0, y0, w, _ = rect
    _vc_fit_line(l1, (x0, y0, w, LINE_H), key + "a")
    _vc_fit_line(l2, (x0, y0 + LINE_H, w, LINE_H), key + "b")


def _render_video_clip(t):
    """Pitch Demo video clips (drivers/video_clips.py, 2026-12-17): Q1 on the board -- the question on
    panels 1+2 and the choices dropping onto panels 3-6 as in the show --, the result, the "But wait!"
    tease of the phone question, and the reveal with its list."""
    from drivers import video_clips as vc
    v = vc.board(t)
    if not v:
        return
    clip, ph, s = v["clip"], v["phase"], v["since"]
    rows = [(0, PANELS[p][1], 64, 16) for p in (1, 3, 5)]
    if ph == "intro":
        _si_bulbs(rows[0], t)
        return
    if ph in ("ask", "answered"):
        right = v["pick"] == clip["correct"]
        if ph == "ask":
            _vc_two("vc_q", clip["board_q"][0], clip["board_q"][1], rows[0])
        else:
            msg = clip["right_text"] if right else clip["wrong_text"]
            if text_width(msg) * 2 <= (rows[0][2] - 2) * 1.15:
                _vc_big(msg, rows[0], invert=s < 1.0 and int(s * 8) % 2 == 0)
            else:
                # "It's" over the answer, two lines
                head, _, rest = msg.partition(" ")
                _vc_two("vc_res", head, rest, rows[0])
                if s < 1.0 and int(s * 8) % 2 == 0:
                    _vc_invert(rows[0])
        for i, pid in enumerate((3, 4, 5, 6)):
            if i >= v["shown"] or i >= len(clip["choices"]):
                continue
            text, inv = clip["choices"][i], False
            if ph == "answered":
                if i == clip["correct"]:
                    inv = s >= 1.0 or int(s * 8) % 2 == 0
                elif i != v["pick"]:
                    text = ""            # the other choices drop away; a wrong pick stays, unlit
            if text:
                _vc_fit_line(text, PANELS[pid], f"vc_c{i}", squeeze=1.17)
            if inv:
                _vc_invert(PANELS[pid])
        return
    if ph == "q2":
        # "But wait!", then Q2 the show's way: the question on panels 1+2, YES / NO dropping onto
        # panels 3 + 4 (green / red), panels 5 + 6 dark -- a True/False question
        if s < vc.BUT_WAIT:
            _si_word(clip["but_wait"], rows[0], s)
            return
        x0, y0, w, _ = rows[0]
        for j, line in enumerate(clip["board_q2"][:2]):
            _vc_fit_line(line, (x0, y0 + j * LINE_H, w, LINE_H), f"vc_q2l{j}")
        for i, pid in enumerate((3, 4, 5, 6)):
            if i < v["shown"] and i < len(clip["q2_choices"]):
                _vc_fit_line(clip["q2_choices"][i], PANELS[pid], f"vc_q2c{i}", squeeze=1.17)
        return
    if ph == "reveal":
        if s < vc.SUB_AT:
            if int(s * 8) % 2 == 0:
                matrix_surface.fill(RED_FULL)
                for r in rows:
                    _vc_big(clip["reveal"], r, invert=True)
            else:
                for r in rows:
                    _vc_big(clip["reveal"], r)
            return
        _vc_big(clip["reveal"], rows[0])
        if clip.get("reveal_pages"):
            # the "Shocking answers" shorts: the rest of the reveal text, a page at a time on panels 3-6
            pages = clip["reveal_pages"]
            k = int((s - vc.SUB_AT) / vc.PAGE_STEP) % len(pages)
            # one line per row of panels (2026-12-17, operator: four lines stacked two to a row were
            # unreadable), each centred in its row
            for j, line in enumerate(pages[k][:2]):
                r = rows[1 + j]
                _vc_fit_line(line, (0, r[1] + (r[3] - LINE_H) // 2, 64, LINE_H), f"vc_pg{k}_{j}", squeeze=1.15)
            return
        if s < vc.LIST_AT:
            _vc_line("vc_sub1", clip["reveal_sub"][0], rows[1])
            _vc_line("vc_sub2", clip["reveal_sub"][1], rows[2])
            return
        items = clip["reveal_list"]
        k = int((s - vc.LIST_AT) / vc.LIST_STEP) % len(items)
        name, year = items[k]
        _vc_line(f"vc_hit{k}", name, rows[1])
        draw_marquee(matrix_surface, "vc_hit_at", f"#2 - {year}", (0, rows[2][1], 64, LINE_H), align="center")
        dots = len(items)
        x = (64 - (dots * 4 - 2)) // 2
        for j in range(dots):
            for dx in (0, 1):
                for dy in (0, 1):
                    matrix_surface.set_at((x + j * 4 + dx, rows[2][1] + 11 + dy), RED_FULL if j <= k else BLACK)
            if j > k:
                matrix_surface.set_at((x + j * 4, rows[2][1] + 11), RED_FULL)


def _render_simon_intro_show(t):
    """2026-12-14 (operator): the new simon.wav as a vaudeville title card on the LED board -- the same
    choreography as the TV video (drivers/simon_intro_show.py): curtains part, the sung word on panels 1+2
    (bulb border on the "placard" lines), the pads on 3-6 lighting on their hits, the X / RAZZ strobe /
    the hook yanking HISTORY offstage, OH YEAH strobes, then S-I-M / O-N-! stamped one letter per sung
    SIMON, LET'S PLAY on top, and the curtains close."""
    from drivers import simon_intro_show as sis
    el = max(0.0, t - state.simon_intro_started_at)
    matrix_surface.fill(BLACK)
    top = TOP_COMBINED
    row2 = (0, PANELS[3][1], MATRIX_WIDTH, PANEL_H)
    row3 = (0, PANELS[5][1], MATRIX_WIDTH, PANEL_H)
    fins = sis.finale_simons()
    fh = sis.final_hit()
    land = sis.land()
    end = sis.length()
    cc0, cc1 = sis.fx("curtain_close")
    co0, co1 = sis.fx("curtain_open")

    # -- the pads (or the finale letters) on panels 3-6 --
    if fins and el >= fins[0] - 0.02:
        letters = "SIMON!"
        n = sum(1 for f in fins if el >= f)
        beat_flash = False
        if el >= fh:
            b = sis.last_beat(el)
            beat_flash = b is not None and el - b < 0.12
        for r, rect in enumerate((row2, row3)):
            # missing letters are spaces, so each letter lands where it will stay
            txt = "".join(letters[r * 3 + k] if r * 3 + k < n else " " for k in range(3))
            fresh = any(0 <= el - fins[i] < 0.07 for i in range(len(fins)) if i // 3 == r)
            if txt.strip():
                _si_big(txt, rect, invert=beat_flash or fresh)
    elif el < land:
        s = (el / land) ** 2 if land > 0 else 1.0
        cx, cy = MATRIX_WIDTH // 2, (row2[1] + row3[1] + PANEL_H) // 2
        hw, hh = max(1, int(32 * s)), max(1, int((row3[1] + PANEL_H - row2[1]) / 2 * s))
        pygame.draw.rect(matrix_surface, RED_FULL, (cx - hw, cy - hh, hw * 2, hh * 2), 1)
        pygame.draw.line(matrix_surface, RED_FULL, (cx, cy - hh), (cx, cy + hh - 1))
        pygame.draw.line(matrix_surface, RED_FULL, (cx - hw, cy), (cx + hw - 1, cy))
    else:
        lv = sis.pad_levels(el)
        for i, pid in enumerate(_SIMON_PANEL_IDS):
            rect = PANELS[pid]
            if lv[i] >= 0.5:
                simon_trip.draw_pad(matrix_surface, rect, t, 1, i)
            elif lv[i] > 0:
                x0, y0, w, h = rect
                k = int((1 - lv[i]) * 7)
                pygame.draw.rect(matrix_surface, RED_FULL, (x0 + k * 2, y0 + k, w - k * 4, h - k * 2))
            else:
                pygame.draw.rect(matrix_surface, RED_DIM, rect, 1)
        m0, m1 = sis.fx("miss")
        if m0 is not None and m0 <= el < m0 + 0.9 and int((el - m0) * 8) % 2 == 0:
            y0, y1 = row2[1], row3[1] + PANEL_H - 1
            for d in (-1, 0, 1):
                pygame.draw.line(matrix_surface, RED_FULL, (8 + d, y0), (55 + d, y1))
                pygame.draw.line(matrix_surface, RED_FULL, (55 + d, y0), (8 + d, y1))
        if sis.in_fx("winner", el):
            k = int(el * 15)
            for j in range(10):
                x, y = (k * 37 + j * 53) % MATRIX_WIDTH, (k * 11 + j * 29) % MATRIX_HEIGHT
                if matrix_surface.get_at((x, y))[0] == 0:
                    matrix_surface.set_at((x, y), RED_FULL)

    # -- panels 1+2: the sung word --
    cur = sis.word_at(el)
    in_slam = any(0 <= el - s < 0.45 for s in sis.slams())
    if el >= fh and fh > 0:
        p = min(1.0, (el - fh) / 0.35)
        txt = "LET'S PLAY"
        tw = text_width(txt)
        x = (MATRIX_WIDTH - tw) // 2
        prev = matrix_surface.get_clip()
        matrix_surface.set_clip((0, top[1], int(MATRIX_WIDTH * p), PANEL_H))
        _si_text(txt, x, top[1] + (PANEL_H - GLYPH_HEIGHT) // 2, top, bold=True)
        matrix_surface.set_clip(prev)
        _si_bulbs(top, t)
    elif fins and el >= fins[0] - 0.02:
        if any(0 <= el - f < 0.3 for f in fins):
            _si_big("SIMON", top, invert=any(0 <= el - f < 0.08 for f in fins))
        _si_bulbs(top, t, step=3)
    elif cur:
        word, at, li = cur
        line = sis.line(li)
        x_shift = 0
        h0, h1 = sis.fx("history")
        if word == "HISTORY" and h0 is not None and el >= h0 + 0.32:
            x_shift = int(((el - h0 - 0.32) / 0.38) ** 2.2 * 80)
        if in_slam and word.startswith("SIMON"):
            _si_big("SIMON", top, invert=True)
        else:
            _si_word(word.rstrip(",").rstrip(), top, el - at, x_shift=x_shift)
        if word == "HISTORY" and h0 is not None and el >= h0:
            # the vaudeville hook: a cane from the right edge, crook round the end of the word
            a = min(1.0, (el - h0) / 0.3)
            tw = text_width(word) * 2 if text_width(word) * 2 <= MATRIX_WIDTH - 2 else text_width(word) + 1
            wx = (MATRIX_WIDTH + tw) // 2 + x_shift
            hx = int(MATRIX_WIDTH + 4 - (MATRIX_WIDTH + 4 - wx) * a) + (x_shift if a >= 1 else 0)
            cy = top[1] + 3
            pygame.draw.line(matrix_surface, RED_FULL, (hx + 3, top[1] + PANEL_H - 3), (MATRIX_WIDTH - 1, top[1] + PANEL_H - 3))
            pygame.draw.arc(matrix_surface, RED_FULL, (hx - 2, cy - 2, 8, 9), -1.2, 3.6, 1)
            pygame.draw.line(matrix_surface, RED_FULL, (hx + 5, cy + 3), (hx + 3, top[1] + PANEL_H - 3))
        if line and line.get("style") == "placard":
            _si_bulbs(top, t)
        r0, r1 = sis.fx("razz")
        if r0 is not None and r0 <= el < r1 + 0.25:
            _si_word("RAZZ!", top, 1.0, invert=int((el - r0) * 12) % 2 == 0)
        if sis.in_fx("oh_yeah", el):
            b = sis.last_beat(el)
            if b is not None and el - b < 0.1:
                matrix_surface.fill(RED_FULL, top)
                _si_word(word.rstrip(","), top, 1.0, invert=True)

    # -- whole-board moments --
    r0, r1 = sis.fx("razz")
    if r0 is not None and r0 <= el < r1 and int((el - r0) * 12) % 2 == 1:
        inv = pygame.Surface((MATRIX_WIDTH, MATRIX_HEIGHT - PANEL_H - 4))
        inv.blit(matrix_surface, (0, 0), (0, row2[1], MATRIX_WIDTH, inv.get_height()))
        arr = pygame.surfarray.pixels3d(inv)
        arr[..., 0] = 255 - arr[..., 0]
        del arr
        matrix_surface.blit(inv, (0, row2[1]))
    if land and land <= el < land + 0.08:
        matrix_surface.fill(RED_FULL)
    if co1 is not None and el < co1:
        _si_curtains(1.0 - (el - co0) / max(0.05, co1 - co0))
    if cc0 is not None and el >= cc0:
        _si_curtains((el - cc0) / max(0.05, cc1 - cc0))
    if el >= end - 0.05:
        matrix_surface.fill(BLACK)


def _render_simon(t):
    """Milton Bradley "Simon" mini-game (joystick secret combo or the
    physical arcade buttons): draws the 4 memory pads on panels 3-6 straight
    from drivers/simon_engine.py's state.simon_* fields -- solid fill while
    state.simon_active_pad names that pad (intro rotation step, computer
    playback step, live input echo, or the loss sequence's correct-answer
    flash), a thin outline otherwise so all 4 stay visible as targets. This
    red monochrome matrix can't show which COLOR is active -- that's what
    drivers/wled_engine.py's per-panel marquee color and the physical LEDs
    are for; this is accent only. Panels 1+2 (TOP_COMBINED) show, per
    phase: "IT'S SIMON!" (intro), "GET READY" (the pause before round 1's
    first tone), "SCORE: N" during actual play, or the rounds cleared
    during the loss flash and the score-review hold that follows it."""
    if state.simon_phase == "go":
        # Tipsy Simon round (2026-12-12): "1 UP" on top, "GO!" on panel 3 (green), the rest blank.
        top = (state.simon_team_label or "1 UP").upper()   # 2026-12-13: the team at the controls, once picked
        draw_marquee(matrix_surface, "simon_status_team", top, TOP_COMBINED, align="center")   # scrolls if long
        draw_marquee(matrix_surface, "simon_go", "GO!", PANELS[3], align="center", scroll=False)
        return
    if state.simon_phase == "final":
        _render_simon_final(t)
        return
    if state.simon_phase == "intro" and _simon_show_on():
        _render_simon_intro_show(t)
        return
    for i, pid in enumerate(_SIMON_PANEL_IDS):
        rect = PANELS[pid]
        if state.simon_active_pad == i:
            # Solid in round 1, trippier every round after (graphics/simon_trip.py).
            rnd = state.simon_round if state.simon_phase in ("playback", "input", "fail") else 1
            simon_trip.draw_pad(matrix_surface, rect, t, rnd, i)
            if state.simon_word_pad == i and t < state.simon_word_until and state.simon_word:
                # Small flashing word/symbol inside the lit square, letters
                # re-cased at random ~10x/s (sTraNgE cAsE) on a black knock-out.
                k = int(t * 10)
                word = "".join(c.upper() if (hash((j, k)) % 2) else c.lower()
                               for j, c in enumerate(state.simon_word))
                tw = text_width(word)
                px = rect[0] + (rect[2] - tw) // 2
                py = rect[1] + (rect[3] - GLYPH_HEIGHT) // 2
                pygame.draw.rect(matrix_surface, BLACK, (px - 2, py - 1, tw + 4, GLYPH_HEIGHT + 2))
                draw_bitmap_text(matrix_surface, word, px, py, clip_rect=rect)
        else:
            pygame.draw.rect(matrix_surface, RED_DIM, rect, 1)

    if state.simon_phase == "intro":
        draw_marquee(matrix_surface, "simon_status", "IT'S SIMON!", TOP_COMBINED, align="center", scroll=False)
    elif state.simon_phase == "get_ready":
        draw_marquee(matrix_surface, "simon_status", "GET READY", TOP_COMBINED, align="center", scroll=False)
    elif state.simon_phase in ("fail", "score_review"):
        rounds_cleared = max(0, state.simon_round - 1)
        draw_marquee(matrix_surface, "simon_status", f"{rounds_cleared} ROUNDS",
                     TOP_COMBINED, align="center", scroll=False)
    else:
        # state.simon_round is the round CURRENTLY being attempted (starts
        # at 1) -- score is rounds actually CLEARED, so this reads 0 until
        # round 1 is cleared, matching the same rounds_cleared math the
        # "fail"/"score_review" branch above already uses.
        draw_marquee(matrix_surface, "simon_status", f"SCORE: {state.simon_round - 1}",
                     TOP_COMBINED, align="center", scroll=False)


def _two_lines(top, bottom, rect, invert=False):
    """Two short lines in one 16-px row (7-px glyphs, a pixel apart), each centred."""
    x0, y0, w, h = rect
    if invert:
        pygame.draw.rect(matrix_surface, RED_FULL, rect)
    for k, line in enumerate((fit_text(top, w), fit_text(bottom, w))):
        lx = x0 + (w - text_width(line)) // 2
        draw_bitmap_text(matrix_surface, line, lx, y0 + 1 + k * (GLYPH_HEIGHT + 1), invert=invert, clip_rect=rect)


def _render_simon_final(t):
    """Tipsy Simon round's game over (2026-12-13, operator), stage by stage (drivers/simon_round.py):
    dethroned -> "<champion> / DETHRONED!" on panels 1+2 (flashing, then wiped away);
    tally     -> the team on top, the points counting up a round at a time on panels 3+4 (a ding each,
                 simon_round.py), then flashing; the rounds on panels 5+6;
    gameover  -> GAME OVER, big, flashing three times on panels 3+4;
    newplayer -> NEW PLAYER? flashing on panels 3+4, NO on panel 5 (yellow), YES on panel 6 (blue)."""
    stage = state.simon_stage or "tally"
    el = t - state.simon_stage_at
    row2 = (0, config.ROW2_Y, config.ROW_WIDTH, config.PANEL_H)
    row3 = (0, config.ROW3_Y, config.ROW_WIDTH, config.PANEL_H)
    team = (state.simon_team_label or "1 UP").upper()
    if stage == "dethroned":
        total = config.SIMON_DETHRONE_SECONDS
        flash = 1.5 <= el < total - 1.0 and int(el * 4) % 2 == 0
        _two_lines((state.simon_dethroned_team or "1 UP").upper(), "DETHRONED!", TOP_COMBINED, invert=flash)
        if el >= total - 1.0:                    # wipe out, left to right, into the score
            frac = min(1.0, (el - (total - 1.0)) / 1.0)
            x0, y0, w, h = TOP_COMBINED
            matrix_surface.fill(BLACK, (x0, y0, int(w * frac), h))
        return
    draw_marquee(matrix_surface, "simon_status_team", team, TOP_COMBINED, align="center")   # scrolls if long
    if stage == "tally":
        rounds = int(state.simon_final_rounds)
        step = max(0.05, float(state.simon_tally_step))
        counted = min(rounds, int(el / step))
        landed = counted >= rounds
        landed_at = rounds * step
        flash = landed and el < landed_at + 2.0 and int((el - landed_at) * 6) % 2 == 0
        if flash:
            pygame.draw.rect(matrix_surface, RED_FULL, row2)
        draw_marquee(matrix_surface, "simon_final_pts", f"{counted * config.SIMON_ROUND_POINTS} PTS", row2,
                     align="center", scroll=False, invert=flash)
        if landed:
            draw_marquee(matrix_surface, "simon_final_rnds", f"{rounds} ROUND{'' if rounds == 1 else 'S'}", row3,
                         align="center", scroll=False)
        return
    if stage == "gameover":
        if el < 3.0 and int(el / 0.5) % 2 == 0:  # on, off -- three times
            _draw_big_words("GAME OVER", row2)
        return
    if stage == "newplayer":
        if int(t * 2.5) % 2 == 0:
            if text_width("NEW PLAYER?") <= row2[2]:
                draw_marquee(matrix_surface, "simon_newp", "NEW PLAYER?", row2, align="center", scroll=False)
            else:
                _two_lines("NEW", "PLAYER?", row2)
        draw_marquee(matrix_surface, "simon_no", "NO", PANELS[5], align="center", scroll=False)
        draw_marquee(matrix_surface, "simon_yes", "YES", PANELS[6], align="center", scroll=False)
        if state.simon_best_label:
            # the best game so far, under the team on top every few seconds
            if int(t / 3.0) % 2 == 1:
                matrix_surface.fill(BLACK, TOP_COMBINED)
                draw_marquee(matrix_surface, "simon_status_best", f"BEST {state.simon_best_points}",
                             TOP_COMBINED, align="center", scroll=False)


def _render_cliff_tally(t):
    """Cliffhanger's closing tally (2026-12-12, like Tipsy Simon's): "FINAL SCORE" / the team on top,
    the points counting up on panels 3+4 then flashing, WON / LOST on panels 5+6."""
    matrix_surface.fill(BLACK)
    el = t - state.cliff_tally_at
    pts = int(state.cliff_tally_points)
    count_s = 2.5
    mag = abs(pts)
    shown = mag if el >= count_s else int(mag * (el / count_s) ** 0.6) // 10 * 10
    sign = "+" if pts >= 0 else "-"
    row2 = (0, config.ROW2_Y, config.ROW_WIDTH, config.PANEL_H)
    row3 = (0, config.ROW3_Y, config.ROW_WIDTH, config.PANEL_H)
    landed = el >= count_s
    flash = landed and el < count_s + 2.0 and int((el - count_s) * 6) % 2 == 0
    team = (state.cliff_tally_team or "1 UP").upper()
    top = "FINAL SCORE" if int(el * 1.5) % 2 == 0 or not landed else team
    draw_marquee(matrix_surface, "cliff_tally_top", top, TOP_COMBINED, align="center", scroll=False)
    if flash:
        pygame.draw.rect(matrix_surface, RED_FULL, row2)
    draw_marquee(matrix_surface, "cliff_tally_pts", f"{sign}{shown} PTS", row2, align="center", scroll=False,
                 invert=flash)
    if landed:
        draw_marquee(matrix_surface, "cliff_tally_res", "WINS!" if pts > 0 else "FELL!", row3,
                     align="center", scroll=False)


def _render_westminster(t):
    """Westminster "Bat Clock" top-of-hour event (Feature Update): full-canvas
    takeover, highest render priority (checked before Space Invaders/Price
    Game/DJ/Quiz in update_matrix_canvas() below). Kept abstract/simple per
    the feature spec -- a full-red flash, then a lightweight particle
    scatter (drivers/westminster_engine.py owns advancing the particle
    positions each frame; this only draws the current snapshot, same
    "engine owns state, renderer owns pixels" split _render_space_invaders
    already uses), then a plain digital time readout spanning the whole
    matrix rather than a literal analog clock face (the rig is a 64x56
    red-only LED matrix -- not enough resolution for a legible clock face)."""
    phase = state.westminster_phase
    if phase == "flash":
        matrix_surface.fill(RED_FULL)
    elif phase == "particles":
        for p in state.westminster_particles:
            x, y = int(round(p["x"])), int(round(p["y"]))
            if 0 <= x < MATRIX_WIDTH and 0 <= y < MATRIX_HEIGHT:
                matrix_surface.set_at((x, y), RED_FULL)
    elif phase == "readout":
        time_str = time.strftime("%H:%M:%S")
        draw_marquee(matrix_surface, "westminster_readout", time_str,
                     (0, 0, MATRIX_WIDTH, MATRIX_HEIGHT), align="center")


# ------------------------------------------------------------
# Song-transition board wipe (2026-08-09): triggered by
# drivers/deck_orchestrator.py the instant a track transition fires.
# Panels 1+2 (top row) slide their content up and off; 3+5 (left column)
# slide left; 4+6 (right column) slide right -- each panel already sits on
# the matrix edge its assigned direction exits through, so nothing bleeds
# into a neighboring panel, it just exits the canvas cleanly. Boards then
# hold black for the rest of `hold_seconds` (the crossfade's own duration
# plus the requested 2s) before normal rendering resumes.
# ------------------------------------------------------------
_SLIDE_DIRECTIONS = {1: "up", 2: "up", 3: "left", 4: "right", 5: "left", 6: "right"}
_SLIDE_OUT_SECONDS = 0.6
_board_wipe_started_at = 0.0
_board_wipe_hold_seconds = 0.0
_board_wipe_snapshots = {}
# Reveal (2026-10-05): when the black hold ends, the new content wipes in
# left -> right over config.TRANSITION_REVEAL_SECONDS instead of popping on,
# in step with the marquee's color sweep (drivers/wled_engine.py).
_board_reveal_started_at = 0.0


def trigger_board_wipe(hold_seconds):
    """Snapshots the current content of all 6 panels and starts the wipe.
    Call this BEFORE matrix_surface gets overwritten for the new track --
    drivers/deck_orchestrator.py calls it from the same per-frame update()
    pass that fires the audio transition, which runs before
    update_matrix_canvas() this frame, so the snapshot still holds
    whatever was on screen the instant before the transition."""
    global _board_wipe_started_at, _board_wipe_hold_seconds, _board_wipe_snapshots
    # Clear the buffer before wiping in (2026-10-17): coming out of the intro,
    # a spin or the menu there is nothing of the old song to slide out.
    fresh = (state.board_wipe_fresh or state.show_spin_active
             or not state.now_playing_path or state.show_phase != "live")
    state.board_wipe_fresh = False
    state.show_first_song_pending_at = 0.0  # the first song's wipe is here: stop holding black
    _board_wipe_snapshots = {} if fresh else {
        pid: matrix_surface.subsurface(rect).copy() for pid, rect in PANELS.items()}
    _board_wipe_started_at = time.time()
    _board_wipe_hold_seconds = hold_seconds


def _render_board_wipe(t):
    """Returns True if the wipe is still overriding this frame's rendering
    (caller should skip its own mode dispatch entirely when this is True)."""
    global _board_wipe_started_at, _board_reveal_started_at
    if _board_wipe_started_at == 0.0:
        return False
    elapsed = t - _board_wipe_started_at
    if elapsed >= _board_wipe_hold_seconds:
        _board_reveal_started_at = _board_wipe_started_at + _board_wipe_hold_seconds
        _board_wipe_started_at = 0.0
        return False

    for pid, rect in PANELS.items():
        x0, y0, w, h = rect
        pygame.draw.rect(matrix_surface, BLACK, rect)
        if elapsed >= _SLIDE_OUT_SECONDS:
            continue  # fully exited -- just held black for the rest of the hold
        snap = _board_wipe_snapshots.get(pid)
        if snap is None:
            continue
        phase = elapsed / _SLIDE_OUT_SECONDS
        direction = _SLIDE_DIRECTIONS[pid]
        if direction == "up":
            matrix_surface.blit(snap, (x0, y0 - int(phase * h)))
        elif direction == "left":
            matrix_surface.blit(snap, (x0 - int(phase * w), y0))
        elif direction == "right":
            matrix_surface.blit(snap, (x0 + int(phase * w), y0))

    # Announcement tag-phrase banner (2026-08-10 fix): update_matrix_canvas()
    # skips its ENTIRE mode dispatch (including _render_dj_mode(), where
    # this banner used to live) for as long as this wipe is active -- so
    # the banner code there was simply never being reached during exactly
    # the dark window it was meant to fill. Drawn directly here instead,
    # after the black fill above, so it actually shows up in that space.
    if state.announcement_banner_from <= t < state.announcement_banner_until:
        banner_text = (state.announcement_banner_text_override
                       or get_announcement_text_for(state.last_announcement_filename)
                       or "[NO ANNOUNCEMENT TEXT SET]")
        draw_marquee(matrix_surface, "announcement_banner", banner_text, TOP_COMBINED, align="center")

    return True


# ------------------------------------------------------------
# TRIVIA NIGHT SHOW FLOW (2026-08-13): Setup / Countdown / scripted-open /
# scripted-close full-matrix takeovers. See drivers/show_engine.py for the
# phase machine this reads; "live" phase isn't handled here at all -- it
# falls straight through to the normal dispatch below, unmodified.
# ------------------------------------------------------------
def _intro_lines(text):
    """One centered line if `text` fits the 64px top strip, else two stacked."""
    w = TOP_COMBINED[2]
    if text_width(text) <= w:
        return [text]
    line1, line2 = wrap_two_lines(text, w)
    return [line1, line2] if line2 else [line1]


def _draw_intro_text(text, x_shift=0, surface=None):
    """Show-open headline across TOP_COMBINED, centered plus x_shift pixels
    (the shift is how the slide-in/out works). Lines wider than the strip are
    stacked on two rows instead of scrolling -- the open is timed to the
    second, so nothing here may scroll."""
    surface = surface or matrix_surface
    x0, y0, w, h = TOP_COMBINED
    lines = _intro_lines(text)
    ys = [y0 + (h - GLYPH_HEIGHT) // 2] if len(lines) == 1 else [y0, y0 + h - GLYPH_HEIGHT]
    for line, y in zip(lines, ys):
        x = x0 + max(0, (w - text_width(line)) // 2) + x_shift
        draw_bitmap_text(surface, line, x, y, clip_rect=TOP_COMBINED)


def _slide_in_shift(progress):
    """progress 0..1 -- starts fully off the right edge, eases to 0."""
    progress = max(0.0, min(1.0, progress))
    return int(TOP_COMBINED[2] * (1.0 - progress))


def _slide_out_shift(progress):
    """progress 0..1 -- starts at 0, eases off the left edge."""
    progress = max(0.0, min(1.0, progress))
    return int(-TOP_COMBINED[2] * progress)


_intro_assemble_cache = {}


def _draw_intro_assemble(text, elapsed):
    """Pixel-assemble: every lit pixel of `text` starts somewhere random in
    the top strip and flies to its place (staggered, ease-out), so the strip
    begins blank and the words build themselves. Done by
    config.SHOW_INTRO_ASSEMBLE_SECONDS."""
    pixels = _intro_assemble_cache.get(text)
    if pixels is None:
        scratch = pygame.Surface((TOP_COMBINED[2], TOP_COMBINED[3]))
        scratch.fill(BLACK)
        _draw_intro_text(text, surface=scratch)
        rng = random.Random(20261014)
        pixels = []
        for y in range(scratch.get_height()):
            for x in range(scratch.get_width()):
                if tuple(scratch.get_at((x, y)))[:3] != BLACK:
                    pixels.append((x, y, rng.uniform(0, scratch.get_width() - 1),
                                   rng.uniform(0, scratch.get_height() - 1), rng.random()))
        _intro_assemble_cache[text] = pixels
    total = config.SHOW_INTRO_ASSEMBLE_SECONDS
    x0, y0 = TOP_COMBINED[0], TOP_COMBINED[1]
    for tx, ty, sx, sy, r in pixels:
        p = (elapsed - r * 0.4 * total) / (0.6 * total)
        if p <= 0.0:
            continue  # this pixel hasn't launched yet
        p = min(1.0, p)
        e = 1.0 - (1.0 - p) ** 3
        px = int(round(sx + (tx - sx) * e))
        py = int(round(sy + (ty - sy) * e))
        matrix_surface.set_at((x0 + px, y0 + py), RED_FULL)


def _draw_intro_panel_word(panel_id, word, align):
    """`word` in one panel, flush to its right (panel 3) or left (panel 4)
    edge -- together they read "Triviacade" across the seam."""
    x0, y0, w, h = PANELS[panel_id]
    tw = text_width(word)
    x = x0 + (w - tw if align == "right" else 0)
    draw_bitmap_text(matrix_surface, word, x, y0 + max(0, (h - GLYPH_HEIGHT) // 2), clip_rect=PANELS[panel_id])


# The decade wheel: a 64x32 scratch surface (panels 3-6 without the
# simulator's 4px row seam) drawn once per frame, then split back onto the
# two rows. Quadrant -> panel: 3 = top-left, 4 = top-right, 5 = bottom-left,
# 6 = bottom-right (geometry/timing live in drivers/intro_wheel.py).
_WHEEL_W, _WHEEL_H = PANEL_W * 2, PANEL_H * 2
_wheel_surface = None
_wheel_quadrant_pixels = None   # panel id -> pixels inside the ellipse and that quadrant
_WHEEL_QUADRANT_ORIGIN = {3: (0, 0), 4: (PANEL_W, 0), 5: (0, PANEL_H), 6: (PANEL_W, PANEL_H)}


def _wheel_geometry():
    global _wheel_surface, _wheel_quadrant_pixels
    if _wheel_surface is None:
        _wheel_surface = pygame.Surface((_WHEEL_W, _WHEEL_H))
        cx, cy = (_WHEEL_W - 1) / 2.0, (_WHEEL_H - 1) / 2.0
        rx, ry = _WHEEL_W / 2.0 - 0.5, _WHEEL_H / 2.0 - 0.5
        _wheel_quadrant_pixels = {}
        for panel, (ox, oy) in _WHEEL_QUADRANT_ORIGIN.items():
            pts = []
            for y in range(oy, oy + PANEL_H):
                for x in range(ox, ox + PANEL_W):
                    if ((x - cx) / rx) ** 2 + ((y - cy) / ry) ** 2 <= 1.0:
                        pts.append((x, y))
            _wheel_quadrant_pixels[panel] = pts
    return _wheel_surface, _wheel_quadrant_pixels


def _wheel_hand_pixels(angle, p, cx, cy, rx, ry):
    """Pixels of the pointer (two spokes thick) plus two dotted "ghost" hands
    trailing it -- spread wide while the wheel is fast, closing up as it
    slows (2026-10-27: more visible movement)."""
    pts = set()
    gap = 3.0 + 10.0 * (1.0 - p) ** 2
    spokes = [(0.0, 1.0, 1), (1.5, 1.0, 1), (gap, 0.9, 2), (2 * gap, 0.75, 3)]
    for back, reach, every in spokes:
        rad = math.radians(angle - back)
        tx, ty = cx + rx * reach * math.sin(rad), cy - ry * reach * math.cos(rad)
        n = int(max(abs(tx - cx), abs(ty - cy))) + 1
        for k in range(2 if every > 1 else 0, n + 1, every):
            f = k / n
            x, y = int(round(cx + (tx - cx) * f)), int(round(cy + (ty - cy) * f))
            if 0 <= x < _WHEEL_W and 0 <= y < _WHEEL_H:
                pts.add((x, y))
    return pts


def _draw_intro_wheel(elapsed):
    """The "spin the wheel" picker on panels 3-6: an outline circle around
    all four, a cross dividing it into the four decade squares, a sweeping
    pointer with the square under it lit, easing to a stop on the rolled
    decade, which then blinks until the next-song trigger."""
    from drivers import intro_wheel
    surf, quads = _wheel_geometry()
    angle, hot_panel, landed = intro_wheel.pointer(elapsed)
    lit = intro_wheel.blink_on(elapsed) if landed else True
    surf.fill(BLACK)

    # the square under the pointer (or the landed one, blinking)
    if lit:
        for x, y in quads[hot_panel]:
            surf.set_at((x, y), RED_FULL if landed else RED_DIM)

    cx, cy = (_WHEEL_W - 1) / 2.0, (_WHEEL_H - 1) / 2.0
    rx, ry = _WHEEL_W / 2.0 - 0.5, _WHEEL_H / 2.0 - 0.5
    divider = BLACK if (landed and lit) else RED_DIM
    pygame.draw.line(surf, divider, (_WHEEL_W // 2 - 1, 0), (_WHEEL_W // 2 - 1, _WHEEL_H - 1))
    pygame.draw.line(surf, divider, (0, _WHEEL_H // 2 - 1), (_WHEEL_W - 1, _WHEEL_H // 2 - 1))
    pygame.draw.ellipse(surf, RED_FULL, (0, 0, _WHEEL_W, _WHEEL_H), 1)

    # decade labels, one per square (the four slide to reach a 50s / 2000s+ target)
    for i, decade in enumerate(intro_wheel.wheel_decades()):
        panel = 3 + i
        ox, oy = _WHEEL_QUADRANT_ORIGIN[panel]
        label = decade[2:4] + "s"   # "1960s" -> "60s"
        on_lit_square = lit and panel == hot_panel
        if landed and panel != hot_panel:
            color = RED_OFF
        elif on_lit_square:
            color = BLACK   # the panels are 1-bit: red on the lit square would vanish
        else:
            color = RED_DIM
        draw_bitmap_text(surf, label, ox + (PANEL_W - text_width(label)) // 2,
                         oy + (PANEL_H - GLYPH_HEIGHT) // 2, color=color)

    if not landed:
        # Inverted, so the hand cuts dark through the lit square and shows
        # lit over the dark ones (1-bit panels: a red hand on red is invisible).
        p = max(0.0, min(1.0, elapsed / max(0.1, state.show_wheel_spin_seconds)))
        for x, y in _wheel_hand_pixels(angle, p, cx, cy, rx, ry):
            surf.set_at((x, y), BLACK if surf.get_at((x, y))[0] > 0 else RED_FULL)
        pygame.draw.circle(surf, RED_FULL, (int(round(cx)), int(round(cy))), 1)

    matrix_surface.blit(surf, (0, PANELS[3][1]), (0, 0, _WHEEL_W, PANEL_H))
    matrix_surface.blit(surf, (0, PANELS[5][1]), (0, PANEL_H, _WHEEL_W, PANEL_H))


def _render_show_intro(t):
    """introTheme.wav choreography (timings: config.SHOW_INTRO_*): pixels
    assemble into "Get Ready!", which slides out for "It's trivia time!",
    which slides out; "Let's Play" cuts in at 9s with "Trivia" / "cade"
    popping onto panels 3 / 4 and holds while the host talks. Once the show
    moves on and the playlist opens with a spin, "spin the wheel" takes the
    top strip while the decade wheel spins on panels 3-6, lands and blinks
    through the decade stab (drivers/show_engine.py)."""
    c = config
    el = t - state.show_phase_started_at
    slide = c.SHOW_INTRO_SLIDE_SECONDS

    if state.show_practice_started_at:
        _render_practice(t)
        return

    if state.show_wheel_started_at:
        _render_spin(t)
        return

    if state.show_practice_hold:
        _render_dj_mode(t)   # host's announcement: the song, the leaderboard / animation cycle (2026-12-04)
        return
    if state.show_practice_done:
        return      # practice is over: dark until the wheel / the first song

    if el >= c.SHOW_INTRO_HOW_TO_AT_SECONDS - slide:
        _render_intro_howto(el)
        return
    if el >= c.SHOW_INTRO_LETS_PLAY_AT_SECONDS:
        _draw_intro_text("Let's Play")
        if el >= c.SHOW_INTRO_TRIVIA_AT_SECONDS:
            _draw_intro_panel_word(3, "Trivia", "right")
        if el >= c.SHOW_INTRO_CADE_AT_SECONDS:
            _draw_intro_panel_word(4, "cade", "left")
        return

    line1, line2 = "Get Ready!", "It's trivia time!"
    if el < c.SHOW_INTRO_ASSEMBLE_SECONDS:
        _draw_intro_assemble(line1, el)
    elif el < c.SHOW_INTRO_LINE2_AT_SECONDS - slide:
        _draw_intro_text(line1)
    elif el < c.SHOW_INTRO_LINE2_AT_SECONDS:
        p = (el - (c.SHOW_INTRO_LINE2_AT_SECONDS - slide)) / slide
        _draw_intro_text(line1, _slide_out_shift(p))
        _draw_intro_text(line2, _slide_in_shift(p))
    elif el < c.SHOW_INTRO_LINE2_OUT_AT_SECONDS - slide:
        _draw_intro_text(line2)
    elif el < c.SHOW_INTRO_LINE2_OUT_AT_SECONDS:
        p = (el - (c.SHOW_INTRO_LINE2_OUT_AT_SECONDS - slide)) / slide
        _draw_intro_text(line2, _slide_out_shift(p))
    # else: 8s -> 9s blank, the beat before "Let's Play" cuts in


# ---- How-to-play screens (2026-12-13, operator; times config.SHOW_INTRO_*_AT_SECONDS) ----
def _intro_screens():
    c = config
    return [("lets_play", c.SHOW_INTRO_LETS_PLAY_AT_SECONDS), ("how_to", c.SHOW_INTRO_HOW_TO_AT_SECONDS),
            ("speed", c.SHOW_INTRO_SPEED_AT_SECONDS), ("all_win", c.SHOW_INTRO_ALL_WIN_AT_SECONDS),
            ("all_wrong", c.SHOW_INTRO_ALL_WRONG_AT_SECONDS), ("game", c.SHOW_INTRO_GAME_AT_SECONDS)]


def _intro_screen_at(el):
    """(screen key, when it began) for the top strip at `el` seconds into the open."""
    cur = ("lets_play", config.SHOW_INTRO_LETS_PLAY_AT_SECONDS)
    for key, at in _intro_screens():
        if el >= at:
            cur = (key, at)
    return cur


def _intro_game_lines():
    """("GAME 1:", "5 ROUNDS") -- the night's game number and this show's rounds."""
    n = len(state.rounds or [])
    game = f"GAME {int(state.night_index) + 1 if state.night_shows else 1}:"
    return (game, f"{n} ROUND{'' if n == 1 else 'S'}") if n else (game.rstrip(":"), "")


def _intro_goal():
    rounds = state.rounds or []
    first = rounds[0] if rounds else {}
    goal = int((first or {}).get("goal") or 0) if str((first or {}).get("type") or "trivia") == "trivia" else 0
    return goal or int(state.game_win_score or config.GAME_WIN_SCORE)


def _draw_intro_top(key, x_shift=0):
    """One how-to-play screen's top-strip words, shifted x_shift px (the slides)."""
    x0, y0, w, h = TOP_COMBINED
    if key == "lets_play":
        _draw_intro_text("Let's Play", x_shift)
    elif key == "how_to":
        text = "HOW TO PLAY"
        tw = text_width(text)
        x = x0 + (w - tw) // 2 + x_shift
        y = y0 + (h - GLYPH_HEIGHT) // 2 - 2
        draw_bitmap_text(matrix_surface, text, x, y, clip_rect=TOP_COMBINED)
        ux0, ux1 = max(x0, x), min(x0 + w - 1, x + tw - 2)
        if ux1 >= ux0:
            pygame.draw.line(matrix_surface, RED_FULL, (ux0, y + GLYPH_HEIGHT + 1), (ux1, y + GLYPH_HEIGHT + 1))
    elif key == "speed":
        _draw_intro_text("SPEED PAYS", x_shift)
    elif key == "all_win":
        _draw_intro_text("ALL WIN?", x_shift)
    elif key == "all_wrong":
        _draw_intro_text("ALL WRONG?", x_shift)
    elif key == "game":
        a, b = _intro_game_lines()
        if not b:
            _draw_intro_text(a, x_shift)
            return
        for k, line in enumerate((a, b)):
            lx = x0 + (w - text_width(line)) // 2 + x_shift
            draw_bitmap_text(matrix_surface, line, lx, y0 + 1 + k * (GLYPH_HEIGHT + 1), clip_rect=TOP_COMBINED)


def _intro_panel_word(panel_id, word):
    x0, y0, w, h = PANELS[panel_id]
    draw_bitmap_text(matrix_surface, word, x0 + (w - text_width(word)) // 2,
                     y0 + (h - GLYPH_HEIGHT) // 2, clip_rect=PANELS[panel_id])


def _render_intro_howto(el):
    """HOW TO PLAY / SCAN QR -> SPEED PAYS -> ALL WIN? WE ALL TOAST (+ bells, green light) -> ALL WRONG?
    ANGRY DUCK! (+ the duck on panels 4 + 5, the honk) -> GAME 1: 5 ROUNDS -> GOAL 1000, held until the
    show moves on. Each top line slides in as the last one slides out, landing on its beat; the lower
    panels cut on the beat. Sounds and lights: drivers/show_engine.py::_intro_cues."""
    c = config
    slide = c.SHOW_INTRO_SLIDE_SECONDS
    beat = c.SHOW_INTRO_BEAT_SECONDS
    screens = _intro_screens()
    nxt = [(k, at) for k, at in screens if at - slide <= el < at]
    if nxt:                       # sliding: the old line out, the new one in
        key, at = nxt[0]
        p = (el - (at - slide)) / slide
        prev = _intro_screen_at(at - 0.001)[0]
        _draw_intro_top(prev, _slide_out_shift(p))
        _draw_intro_top(key, _slide_in_shift(p))
        if prev == "lets_play":
            _draw_intro_panel_word(3, "Trivia", "right")
            _draw_intro_panel_word(4, "cade", "left")
        return
    key, at = _intro_screen_at(el)
    _draw_intro_top(key)
    since = el - at
    if key == "how_to":
        if int(since / beat) % 2 == 0:            # SCAN QR flashing, a beat on, a beat off
            _intro_panel_word(3, "SCAN")
            _intro_panel_word(4, "QR")
    elif key == "all_win":
        toast = el - c.SHOW_INTRO_TOAST_AT_SECONDS
        words = [(3, "WE"), (4, "ALL"), (6, "TOAST")]
        for i, (panel, word) in enumerate(words):
            if since < i * beat:
                continue                          # popping on, a beat apart
            if 0 <= toast < c.SHOW_INTRO_BELLS * beat:
                hit = int(toast / beat)           # a bell per beat: WE, ALL, TOAST flash in turn, then all
                if (hit == i or hit >= len(words)) and (toast % beat) < beat * 0.5:
                    pygame.draw.rect(matrix_surface, RED_FULL, PANELS[panel])
                    x0, y0, w, h = PANELS[panel]
                    draw_bitmap_text(matrix_surface, word, x0 + (w - text_width(word)) // 2,
                                     y0 + (h - GLYPH_HEIGHT) // 2, invert=True, clip_rect=PANELS[panel])
                    continue
            _intro_panel_word(panel, word)
    elif key == "all_wrong":
        _intro_panel_word(3, "ANGRY")
        _intro_panel_word(6, "DUCK!")
        _draw_angry_duck(since)
    elif key == "game" and el >= c.SHOW_INTRO_GOAL_AT_SECONDS:
        _intro_panel_word(3, "GOAL")
        _intro_panel_word(4, str(_intro_goal()))


# The angry duck (2026-12-13): 13x8, facing right, scaled x2 to fill a 32x16 panel. A slanted brow
# over the eye; the quacking frame opens the beak.
_ANGRY_DUCK = [
    "......####...",
    ".....#.####..",
    ".....##.#####",
    "#.....#####..",
    "##....#####..",
    "###########..",
    ".##########..",
    "..########...",
]
_ANGRY_DUCK_QUACK = [
    "......####...",
    ".....#.######",
    ".....##.##...",
    "#.....#######",
    "##....#####..",
    "###########..",
    ".##########..",
    "..########...",
]
_ANGRY_DUCK_FLAP = [
    "..##..####...",
    ".###.#.######",
    "####.##.##...",
    "##.##.#######",
    "##....#####..",
    "###########..",
    ".##########..",
    "..########...",
]


def _stamp_duck(rows, panel_id, dx, dy, mirror):
    x0, y0, w, h = PANELS[panel_id]
    cols = len(rows[0])
    ox = x0 + (w - cols * 2) // 2 + dx
    for r, row in enumerate(rows):
        for col, ch in enumerate(row):
            if ch != "#":
                continue
            cc = cols - 1 - col if mirror else col
            for sx in (0, 1):
                for sy in (0, 1):
                    px, py = ox + cc * 2 + sx, y0 + r * 2 + sy + dy
                    if x0 <= px < x0 + w and y0 <= py < y0 + h:
                        matrix_surface.set_at((px, py), RED_FULL)


def _draw_angry_duck(since):
    """ALL WRONG? -- the angry duck hops between panels 4 and 5 every two beats, stamping and quacking on
    the beat (facing the middle: left on panel 4, right on panel 5); from the honk on it's on both,
    flapping and shaking."""
    c = config
    beat = c.SHOW_INTRO_BEAT_SECONDS
    b = since / beat
    on_beat = (since % beat) < beat * 0.35
    if since >= c.SHOW_INTRO_HONK_AFTER_SECONDS:
        shake = (-1, 1)[int(since * 16) % 2]
        rows = _ANGRY_DUCK_FLAP if int(since * 8) % 2 == 0 else _ANGRY_DUCK_QUACK
        _stamp_duck(rows, 4, shake, 0, True)
        _stamp_duck(rows, 5, -shake, 0, False)
        return
    panel = 4 if int(b / 2) % 2 == 0 else 5
    rows = _ANGRY_DUCK_QUACK if on_beat else _ANGRY_DUCK
    _stamp_duck(rows, panel, 0, 0 if on_beat else 0, panel == 4)


def _render_practice(t):
    """Practice round (2026-12-03, drivers/show_engine.py): the open's "Let's Play" slides away (the
    "Trivia" / "cade" words go with it), "PRACTICE!" slides in on the top strip, and once the question
    is asked it is drawn exactly like any other question."""
    if state.mode == state.MODE_GAME:
        _render_quiz_mode(t)
        return
    el = t - state.show_practice_started_at
    if el >= config.PRACTICE_QUESTION_AT_SECONDS:
        return      # the question has been and gone: dark while the show moves on
    slide = config.SHOW_INTRO_SLIDE_SECONDS
    if state.show_practice_wipe:
        if el < slide:
            # whichever screen the open had reached when it moved on slides away (2026-12-13)
            key = _intro_screen_at(state.show_practice_started_at - state.show_phase_started_at)[0]
            _draw_intro_top(key, _slide_out_shift(el / slide))
            return
        el -= slide
    if el < slide:
        _draw_intro_text("PRACTICE!", _slide_in_shift(el / slide))
    else:
        _draw_intro_text("PRACTICE!")


def _render_show_outro(t):
    """ShowEnd.mp3 choreography: the champion (or thanks-for-playing)
    banner for as long as the song's playing, then an indefinite hold on
    the contact-info card -- both keyed off the same
    state.show_outro_music_ends_at drivers/lighting_engine.py's DMX side
    reads too, so LED and DMX can never drift out of sync with each other."""
    if t < state.show_outro_music_ends_at:
        # A night's last show (2026-12-12): two stages -- this game's winner, then the night's.
        two = state.show_outro_message2
        half = state.show_phase_started_at + (state.show_outro_music_ends_at - state.show_phase_started_at) * 0.5
        if two and t >= half:
            draw_marquee(matrix_surface, "show_outro_banner2", two, TOP_COMBINED, align="center")
        else:
            draw_marquee(matrix_surface, "show_outro_banner", state.show_outro_message,
                         TOP_COMBINED, align="center")
    else:
        draw_marquee(matrix_surface, "show_outro_contact", config.SHOW_END_LED_CONTACT_TEXT,
                     TOP_COMBINED, align="center")


def _render_spin(t):
    """A wheel spin (show open or mid-show, drivers/show_engine.py)."""
    _draw_intro_text("spin the wheel")
    if state.show_wheel_started_at:
        _draw_intro_wheel(t - state.show_wheel_started_at)


def _render_show_phase(t):
    """Setup = the panel menu (drivers/panel_menu.py, drawn by
    graphics/menu_pages.py). Countdown = a web-scheduled start. "Dark" (BLACK)
    deliberately renders nothing -- matrix_surface is already filled BLACK by
    update_matrix_canvas() before this is called. Intro/Outro run their
    scripted choreography above."""
    phase = state.show_phase
    if phase == "setup":
        if not state.setup_blank:   # blank (already BLACK) while the admin sets up a new game
            from graphics import menu_pages
            menu_pages.draw(matrix_surface)
    elif phase == "countdown":
        remaining = max(0, int(state.show_scheduled_start_at - t))
        h, rem = divmod(remaining, 3600)
        m, sec = divmod(rem, 60)
        clock = f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"
        x0, y0, w, hh = TOP_COMBINED
        draw_marquee(matrix_surface, "show_countdown_1", "SHOW STARTS IN", (x0, y0, w, hh // 2), align="center")
        draw_marquee(matrix_surface, "show_countdown_2", clock, (x0, y0 + hh // 2, w, hh - hh // 2), align="center")
    elif phase == "dark":
        pass
    elif phase == "intro":
        _render_show_intro(t)
    elif phase == "outro":
        _render_show_outro(t)


def _draw_cpu_temp_overlay():
    """Panel 5 overlay (2026-08-20, Joy Assign page): drawn for as long as
    state.cpu_temp_overlay_active is True (inputs/gamepad.py's per-frame
    hardware poll of the configured trigger button/combo). Applied in
    update_matrix_canvas() AFTER all normal per-frame rendering below, on
    top of whatever else panel 5 would otherwise show -- a true "while
    engaged" overlay that works regardless of show_phase/mode, rather than
    needing its own check duplicated into every render path (setup,
    win celebration, DJ/Game/Space Invaders, ...) the way a check earlier
    in the pipeline would."""
    temp_c = power_monitor.read_cpu_temp_c()
    text = f"CPU {temp_c:.0f}C" if temp_c is not None else "CPU N/A"
    draw_marquee(matrix_surface, "cpu_temp_overlay", text, PANELS[5], align="center", scroll=False)


# Warning triangle with "!" (9x8), for the network-trouble sign.
_NET_WARNING_BITMAP = (
    "....#....",
    "...#.#...",
    "...#.#...",
    "..#.#.#..",
    "..#.#.#..",
    ".#.....#.",
    ".#..#..#.",
    "#########",
)


def _draw_net_warning(t):
    """Phones can't reach the game reliably (drivers/net_health_engine.py):
    a blinking warning sign in panel 2's top-right corner, on top of
    everything, for as long as the trouble lasts. 1-bit panels, so it's a
    shape, not a colour."""
    if (t % 1.0) >= 0.6:
        return
    px, py, pw, _ph = PANELS[2]
    w, h = len(_NET_WARNING_BITMAP[0]), len(_NET_WARNING_BITMAP)
    x0, y0 = px + pw - w - 1, py
    matrix_surface.fill(BLACK, (x0 - 1, y0, w + 2, h + 1))
    for row, line in enumerate(_NET_WARNING_BITMAP):
        for col, ch in enumerate(line):
            if ch == "#":
                matrix_surface.set_at((x0 + col, y0 + row), RED_FULL)


def _draw_medley_banner(t, row_panel=3):
    """"MEDLEY TIME!" across one row (panels 3+4 by default; 5+6 while the
    medley game uses the middle row) for as long as a Dance Medley runs:
    scrolls along the row while bobbing up and down."""
    x0, y0, w, h = PANELS[row_panel][0], PANELS[row_panel][1], PANEL_W * 2, PANEL_H
    matrix_surface.fill(BLACK, (x0, y0, w, h))
    text = "FASTEST FINGER!"
    tw = text_width(text)
    gap = 16
    span = tw + gap
    offset = (t * config.MEDLEY_BANNER_SCROLL_PX_PER_SEC) % span
    bob = int(round(config.MEDLEY_BANNER_BOB_PX * math.sin(t * 2 * math.pi / config.MEDLEY_BANNER_BOB_PERIOD_SECONDS)))
    y = y0 + (h - 7) // 2 + bob
    for k in (0, 1):
        draw_bitmap_text(matrix_surface, text, x0 - offset + k * span, y, color=RED_FULL, clip_rect=(x0, y0, w, h))


def _draw_medley_progress(t):
    """Songs-remaining countdown along the bottom pixel row of panels 1+2 (the
    7px font leaves that row free in both text lines): one segment per song,
    anchored at the left. The bar starts full and shrinks toward the left as
    songs finish; its right-hand end is the song playing now (pulsing white),
    the green segments before it are the songs still to come. Drawn over
    whatever else panels 1+2 show."""
    n = state.medley_count
    if n <= 0:
        return
    tx, ty, tw, th = TOP_COMBINED
    y = ty + th - 1
    gap = 1 if n * 2 <= tw else 0
    seg_w = max(1, (tw - gap * (n - 1)) // n)
    x0 = tx + (tw - (seg_w * n + gap * (n - 1))) // 2
    cur = state.medley_pos - 1            # index of the hook playing now (-1 = not started)
    left = n - max(0, cur)                # songs left, counting the one playing
    pulse = 120 + int(135 * (0.5 + 0.5 * math.sin(t * 6.0)))
    last_song = cur >= 0 and left == 1
    blink_on = int(t * 3.0) % 2 == 0          # last song: the one remaining element blinks on/off
    for k in range(left):
        if last_song:
            if not blink_on:
                continue
            color = (255, 255, 255)
        else:
            color = (pulse, pulse, pulse) if (cur >= 0 and k == left - 1) else (0, 200, 0)
        matrix_surface.fill(color, (x0 + k * (seg_w + gap), y, seg_w, 1))


def _medley_panel_choice(t, panel_id, label, picked, flash):
    x0, y0, w, h = PANELS[panel_id]
    matrix_surface.fill(BLACK, (x0, y0, w, h))
    draw_marquee(matrix_surface, f"medley_choice_{panel_id}", label, PANELS[panel_id], align="center", scroll=False)
    if picked or (flash and int(t * 2.5) % 2 == 0):
        pygame.draw.rect(matrix_surface, RED_FULL, (x0, y0, w, h), 1)


def _draw_medley_game(t):
    """Dance Medley game on the LEDs: panels 1+2 "This is <Artist>?", panels
    3/4 True / False (green / red arcade buttons), the banner moves to panels
    5+6. For a few seconds after each hook, the previous statement's answer."""
    from drivers import medley_game
    now = time.time()
    q, rv = state.medley_q, state.medley_reveal
    tx, ty, tw, th = TOP_COMBINED
    showing_reveal = rv is not None and now < rv["until"]
    showing_q = q is not None and medley_game.enabled() and now < q["deadline"]
    if not (showing_reveal or showing_q):
        return False
    matrix_surface.fill(BLACK, TOP_COMBINED)
    if showing_reveal:
        draw_marquee(matrix_surface, "medley_rv1", "That was", (tx, ty, tw, LINE_H), align="center", scroll=False)
        draw_marquee(matrix_surface, "medley_rv2", rv["real"], (tx, ty + LINE_H, tw, LINE_H), align="center")
        _medley_panel_choice(t, 3, "True", rv["panel"] is True, flash=rv["was_true"])
        _medley_panel_choice(t, 4, "False", rv["panel"] is False, flash=not rv["was_true"])
    else:
        draw_marquee(matrix_surface, "medley_q1", "This is", (tx, ty, tw, LINE_H), align="center", scroll=False)
        draw_marquee(matrix_surface, "medley_q2", q["shown"] + "?", (tx, ty + LINE_H, tw, LINE_H), align="center")
        if now < q["opens"]:   # listen window: no True / False yet
            matrix_surface.fill(BLACK, PANELS[3])
            matrix_surface.fill(BLACK, PANELS[4])
        else:
            _medley_panel_choice(t, 3, "True", q["panel"] is True, flash=False)
            _medley_panel_choice(t, 4, "False", q["panel"] is False, flash=False)
    _draw_medley_banner(t, row_panel=5)
    return True


def _draw_medley_rows(rows):
    """Fastest Finger leaderboard on panels 3-6, one team per panel: the points ("400" -- the
    "1." rank was dropped 2026-12-04 so every digit fits) over the team name
    (the name scrolls if it doesn't fit 32px -- it used to be cut off on one line, 2026-11-23)."""
    for k, pid in enumerate((3, 4, 5, 6)):
        x0, y0, w, h = PANELS[pid]
        matrix_surface.fill(BLACK, (x0, y0, w, h))
        if k < len(rows):
            r = rows[k]
            draw_marquee(matrix_surface, f"medley_rank_{pid}", str(r['points']), (x0, y0, w, LINE_H),
                         align="center", scroll=False)
            draw_marquee(matrix_surface, f"medley_row_{pid}", r["initials"], (x0, y0 + LINE_H, w, LINE_H),
                         align="center")


def _draw_medley_results(t):
    """End of a medley with the game on: "WINNER" + the winning team on panels 1+2 (the name scrolls
    if it's too wide), the leaderboard (top 4) on panels 3-6."""
    tx, ty, tw, th = TOP_COMBINED
    matrix_surface.fill(BLACK, TOP_COMBINED)
    rows = state.medley_results[:4]
    if rows:
        draw_marquee(matrix_surface, "medley_res1", "WINNER", (tx, ty, tw, LINE_H), align="center", scroll=False)
        draw_marquee(matrix_surface, "medley_res2", rows[0]["initials"], (tx, ty + LINE_H, tw, LINE_H), align="center")
    else:
        draw_marquee(matrix_surface, "medley_res1", f"{state.medley_songs_total} total songs", (tx, ty, tw, LINE_H),
                     align="center", scroll=False)
    _draw_medley_rows(rows)


def _draw_text_2x(text, x, y, color):
    """Double-size 5x7 glyphs (each pixel a 2x2 block, 1px gap between
    letters -- "WHO" is exactly 32px, one full panel)."""
    from graphics.text_render import _glyph_for, _glyph_width
    cx = x
    for ch in text:
        g = _glyph_for(ch)
        for r, row in enumerate(g):
            for c, px in enumerate(row):
                if px == "1":
                    matrix_surface.fill(color, (cx + c * 2, y + r * 2, 2, 2))
        cx += _glyph_width(g) * 2 + 1


def _text_2x_width(text):
    return sum(char_width(ch) * 2 + 1 for ch in text) - 1 if text else 0


def _split_two_lines(text):
    """Two lines for a word/pair too wide for one: the most even split at a
    space, or a long single word cut in half (SOME / BODY)."""
    words = text.split()
    if len(words) > 1:
        best = min(range(1, len(words)),
                   key=lambda k: abs(text_width(" ".join(words[:k])) - text_width(" ".join(words[k:]))))
        return " ".join(words[:best]), " ".join(words[best:])
    half = (len(text) + 1) // 2
    return text[:half], text[half:]


def _tight_width(line):
    """Width with no gap between letters (6 capitals = 30px)."""
    return text_width(line) - GLYPH_GAP * (len(line) - 1) if line else 0


def hook_layout(text, w=PANEL_W):
    """How a hook-words panel text is drawn: ("2x", [text]) if double size
    fits, else ("lines", [(line, tight)...]) -- one line, or two at a "|"
    or the most even split. tight = letters drawn touching, for 6-letter
    words. None if it can't fit."""
    if "|" not in text and _text_2x_width(text) <= w:
        return "2x", [text]
    if "|" in text:
        lines = text.split("|", 1)
    elif text_width(text) <= w or _tight_width(text) <= w:
        lines = [text]
    else:
        lines = list(_split_two_lines(text))
    out = []
    for line in lines:
        if text_width(line) <= w:
            out.append((line, False))
        elif _tight_width(line) <= w:
            out.append((line, True))
        else:
            return None
    return "lines", out


def _draw_tight(text, x, y, color, clip):
    cx = x
    for ch in text:
        draw_bitmap_text(matrix_surface, ch, cx, y, color=color, clip_rect=clip)
        cx += char_width(ch)


def _draw_hook_word(pid, text, pop):
    """One panel's word (see hook_layout). `pop` = just landed: drawn
    inverted (lit panel, dark letters)."""
    x0, y0, w, h = PANELS[pid]
    fg, bg = (BLACK, RED_FULL) if pop else (RED_FULL, BLACK)
    matrix_surface.fill(bg, (x0, y0, w, h))
    clip = (x0, y0, w, h)
    layout = hook_layout(text, w)
    if layout is None:
        layout = ("lines", [(text.replace("|", " "), False)])
    mode, lines = layout
    if mode == "2x":
        _draw_text_2x(text, x0 + (w - _text_2x_width(text)) // 2, y0 + (h - 14) // 2, fg)
        return
    top = y0 + (h - (len(lines) * LINE_H - 1)) // 2
    for k, (line, tight) in enumerate(lines):
        lw = _tight_width(line) if tight else text_width(line)
        x = x0 + max(0, (w - lw) // 2)
        if tight:
            _draw_tight(line, x, top + k * LINE_H, fg, clip)
        else:
            draw_bitmap_text(matrix_surface, line, x, top + k * LINE_H, color=fg, clip_rect=clip)


def _draw_hook_words(t):
    """Hook words (drivers/hook_words.py): panels 3-6 go dark, then each
    panel's word appears as it's sung. DJ mode only."""
    from drivers import hook_words
    if state.mode != state.MODE_DJ or state.medley_active or state.show_phase != "live" or state.win_sequence_active:
        return
    # Never over a question (Mark, 2026-11-17: "WHOLE LOTTA SHAKIN' GOIN' ON"
    # blanked the answer panels): the Mystery Band teaser/reveal, a loaded
    # question that is still open, or a question's brief answer reveal.
    if (state.mystery_active or state.price_game_active
            or (state.factoid_choices and (not state.quiz_locked
                or time.time() - state.quiz_graded_at < config.QUIZ_TF_CORRECTION_HOLD_SECONDS))):
        return
    on = hook_words.active(t)
    if not on:
        return
    panels, shown = on
    for pid, text, at in zip((3, 4, 5, 6), panels, shown):
        if at is None:
            matrix_surface.fill(BLACK, PANELS[pid])
        else:
            _draw_hook_word(pid, text, pop=(t - at) < config.HOOK_WORDS_POP_SECONDS)


def _draw_trivia_confirm():
    """"TRIVIA QUESTION?" YES/NO confirm over the live jukebox screen (green
    button = YES on panel 3, red = NO on panel 4)."""
    for rect in (TOP_COMBINED, PANELS[3], PANELS[4]):
        matrix_surface.fill(BLACK, rect)
    draw_marquee(matrix_surface, "trivia_confirm_banner", "TRIVIA QUESTION?", TOP_COMBINED, align="center")
    draw_marquee(matrix_surface, "trivia_confirm_yes", "YES", PANELS[3], align="center", scroll=False)
    draw_marquee(matrix_surface, "trivia_confirm_no", "NO", PANELS[4], align="center", scroll=False)


_reveal_cells = []      # (rect, pos) per block for the running reveal
_reveal_cells_for = None


def _reveal_cells_build(style):
    """Blocks (2x2 px; config.TRANSITION_PIXEL_BLOCK for the pixel
    dissolve) with their order along the style's sweep, from the same
    drivers/transition_shapes.pos() the marquee uses."""
    import random
    from drivers import transition_shapes
    size = config.TRANSITION_PIXEL_BLOCK if style == "pixel" else 2
    cells = []
    for by in range(0, MATRIX_HEIGHT, size):
        for bx in range(0, MATRIX_WIDTH, size):
            x = (bx + size / 2) / MATRIX_WIDTH
            y = (by + size / 2) / MATRIX_HEIGHT
            cells.append(((bx, by, size, size),
                          transition_shapes.pos(style, x, y, random.random())))
    return cells


def _apply_board_reveal(t):
    """Masks the not-yet-revealed part of this frame's fresh content black
    while the post-wipe reveal runs, in state.transition_style's order
    (drivers/transition_shapes.py) -- the "flash" style fades the whole
    board up instead."""
    global _board_reveal_started_at, _reveal_cells, _reveal_cells_for
    if _board_reveal_started_at == 0.0:
        return
    p = (t - _board_reveal_started_at) / config.TRANSITION_REVEAL_SECONDS
    if p >= 1.0 or state.show_phase != "live":
        _board_reveal_started_at = 0.0
        return
    style = state.transition_style
    # p < 0 (a medley hook's reveal scheduled ahead): everything masked.
    if style == "flash":
        veil = pygame.Surface((MATRIX_WIDTH, MATRIX_HEIGHT))
        veil.fill(BLACK)
        veil.set_alpha(int(255 * min(1.0, 1.0 - p)))
        matrix_surface.blit(veil, (0, 0))
        return
    key = (_board_reveal_started_at, style)
    if _reveal_cells_for != key:
        _reveal_cells, _reveal_cells_for = _reveal_cells_build(style), key
    for rect, d in _reveal_cells:
        if d > p:
            pygame.draw.rect(matrix_surface, BLACK, rect)


def start_reveal_at(ts):
    """Medley hook change (drivers/medley_engine._hook_fx): the board goes
    black now and reveals in state.transition_style's shape from `ts`,
    in step with the marquee -- no slide-out/hold like a song change."""
    global _board_reveal_started_at
    _board_reveal_started_at = ts


def _draw_ff_intro(now):
    """Fastest Finger intro (drivers/round_engine.py): the board wipes dark left to right, then each
    word of config.FF_INTRO_WORDS lands on its panel on cue and stays."""
    el = now - state.ff_intro_started_at
    wipe = config.FF_INTRO_WIPE_SECONDS
    if el < wipe:
        w = int(MATRIX_WIDTH * max(0.0, el) / wipe)
        matrix_surface.fill(BLACK, (0, 0, w, MATRIX_HEIGHT))
        return
    matrix_surface.fill(BLACK)
    words = config.WHM_INTRO_WORDS if state.ff_intro_kind == "whm" else config.FF_INTRO_WORDS
    if state.ff_intro_kind == "whm" and state.round_decade:
        # the decade the round's price questions come from, on the otherwise empty panel 5
        words = tuple(words) + ((config.WHM_INTRO_DECADE_AT, state.round_decade,
                                 config.WHM_INTRO_DECADE_PANEL, "center"),)
    for at, word, panel, align in words:
        if el < at:
            continue
        px, py, pw, ph = config.PANELS[panel]
        tw = text_width(word)
        if align == "left" or tw > pw and align != "right":
            x = px + 1
        elif align == "right" or tw > pw:
            x = px + pw - tw
        else:
            x = px + (pw - tw) // 2
        # a word flashes inverted for its first moment, then sits plain
        fresh = el - at < 0.12
        if fresh:
            matrix_surface.fill(RED_FULL, (max(0, x - 1), py + 3, tw + 2, 9))
        draw_bitmap_text(matrix_surface, word, x, py + (ph - 7) // 2, color=BLACK if fresh else RED_FULL)


def _draw_cliff_panels(c):
    """Cliffhanger on the LED panels: top row the game + song, middle the guess and the real year,
    bottom the years off and the running total."""
    matrix_surface.fill(BLACK)
    rows = [("CLIFFHANGER", f"SONG {c['song']} OF {c['songs']}")]
    if c["phase"] in ("buzz", "climb"):
        # 2026-12-18 operator: no giveaway (years off / total) while he climbs -- just the game name
        draw_marquee(matrix_surface, "cliff0a", rows[0][0], (config.PANELS[1][0], config.PANELS[1][1], PANEL_W * 2, 8), align="center")
        draw_marquee(matrix_surface, "cliff0b", rows[0][1], (config.PANELS[1][0], config.PANELS[1][1] + 8, PANEL_W * 2, 8), align="center")
        return
    if c["guess"] is not None and c.get("title"):
        rows[0] = (c["title"].upper(), (c.get("artist") or "").upper())   # the answer: which song it was
    # Top row spans panels 1+2. Rows 2 and 3 (2026-12-18 operator: no word split across the panel seam):
    # each panel gets its own words -- (top line, bottom line), or one word centred on the panel.
    tot = f"{c['total']}/{c['spaces']}"
    if c["guess"] is not None:
        cells = {3: ("GUESS", "YEAR"), 4: (str(c["guess"]), str(c["year"])),
                 5: ("OFF", "TOTAL"), 6: (str(c["off"]), tot)}
    else:
        cells = {3: ("GUESS", "THE"), 4: ("YEAR!",), 5: ("TOTAL",), 6: (tot,)}
    if c["phase"] in ("fall", "result"):
        cells[5] = ("HE", "FELL!") if c["result"] != "win" else ("SAFE!",)
        cells[6] = ("TOTAL", tot)
    l1, l2 = rows[0]
    x, y = config.PANELS[1][0], config.PANELS[1][1]
    if l1:
        draw_marquee(matrix_surface, "cliff0a", l1, (x, y, PANEL_W * 2, 8), align="center")
    if l2:
        draw_marquee(matrix_surface, "cliff0b", l2, (x, y + 8, PANEL_W * 2, 8), align="center")
    for pid, lines in cells.items():
        x, y = config.PANELS[pid][0], config.PANELS[pid][1]
        ys = [y + (PANEL_H - 8) // 2] if len(lines) == 1 else [y, y + 8]
        for j, (line, ly) in enumerate(zip(lines, ys)):
            draw_marquee(matrix_surface, f"cliff{pid}{j}", line, (x, ly, PANEL_W, 8), align="center")


_NARROW_QMARK = ("010", "101", "001", "010", "010", "000", "010")   # 3 px "?" for words that don't fit


def _draw_word_in_panel(pid, word):
    """One word centred on its panel. A word wider than the panel ending in "?" ("DEBUT?", 35 px)
    gets a 3 px question mark tucked under the last letter's arm (32 px)."""
    px, py, pw, ph = config.PANELS[pid]
    y = py + (ph - 7) // 2
    tw = text_width(word)
    if tw <= pw or not word.endswith("?"):
        draw_bitmap_text(matrix_surface, word, px + max(0, (pw - tw) // 2), y, clip_rect=config.PANELS[pid])
        return
    head = word[:-1]
    last = head[-1:]
    from config import FONT_5X7
    g = FONT_5X7.get(last) or FONT_5X7.get(" ")
    # how far the "?" can tuck in: never closer than one blank pixel on any row
    room = min((len(r) - 1 - r.rfind("1") if "1" in r else 9) + (q.find("1") if "1" in q else 9)
               for r, q in zip(g, _NARROW_QMARK))
    gap = max(0, min(1, 1 - room))
    total = text_width(head) + gap + 3
    x = px + max(0, (pw - total) // 2)
    draw_bitmap_text(matrix_surface, head, x, y, clip_rect=config.PANELS[pid])
    qx = x + text_width(head) + gap
    for ry, row in enumerate(_NARROW_QMARK):
        for rx, bit in enumerate(row):
            if bit == "1" and px <= qx + rx < px + pw:
                matrix_surface.set_at((qx + rx, y + ry), RED_FULL)


def _wipe_mask(el, seconds):
    """Left-to-right wipe-in: blacks out the part of the board the wipe hasn't reached yet."""
    if el >= seconds:
        return
    x = int(MATRIX_WIDTH * max(0.0, el) / seconds)
    matrix_surface.fill(BLACK, (x, 0, MATRIX_WIDTH - x, MATRIX_HEIGHT))
    if 0 <= x < MATRIX_WIDTH:
        matrix_surface.fill(RED_FULL, (x, 0, 1, MATRIX_HEIGHT))      # the wipe's bright leading edge


def _draw_cliff_pregame(now, started):
    """Cliffhanger round pregame (drivers/cliffhanger_engine.py): the title alone on panels 1+2 (the
    marquee runs its movie chase around them), the other panels dark."""
    matrix_surface.fill(BLACK)
    text = config.CLIFF_TITLE_TEXT
    tx, ty, tw, th = TOP_COMBINED
    w = text_width(text)
    draw_bitmap_text(matrix_surface, text, tx + max(0, (tw - w) // 2), ty + (th - 7) // 2, clip_rect=TOP_COMBINED)
    el = now - started
    if el < config.CLIFF_TITLE_WIPE_SECONDS:
        x = int(tw * max(0.0, el) / config.CLIFF_TITLE_WIPE_SECONDS)
        matrix_surface.fill(BLACK, (tx + x, ty, tw - x, th))


def _draw_cliff_question(now, t0):
    """BEGIN GAME: "What year did this song debut?" wipes in, one word per panel."""
    matrix_surface.fill(BLACK)
    for pid, word in config.CLIFF_QUESTION_WORDS:
        _draw_word_in_panel(pid, word)
    _wipe_mask(now - t0, config.CLIFF_QUESTION_WIPE_SECONDS)


def update_matrix_canvas():
    _update_matrix_canvas_layers()
    # 2026-12-17 (operator): the question countdown's red strobe + siren -> "HURRY UP!" on panels
    # 1+2 for the length of each flash, on top of every round's board; the panels return when it's off.
    if not state.lights_out:
        from drivers import strobe_engine
        if strobe_engine.hurry_lit():
            _draw_hurry_up()


def _draw_hurry_up():
    tx, ty, tw, th = TOP_COMBINED
    matrix_surface.fill(BLACK, (tx, ty, tw, th))
    text = "HURRY UP!"
    w = text_width(text)
    draw_bitmap_text(matrix_surface, text, tx + (tw - w) // 2, ty + (th - 7) // 2, color=RED_FULL,
                     clip_rect=(tx, ty, tw, th))


def _update_matrix_canvas_layers():
    _render_matrix_canvas_content()
    from drivers import cliffhanger_engine
    _cv = cliffhanger_engine.view()
    if _cv is None and cliffhanger_engine.pregame_active():
        _draw_cliff_pregame(time.time(), cliffhanger_engine._pre["started"])
        if state.lights_out:
            matrix_surface.fill(BLACK)
        return
    if state.cliff_tally_at and time.time() - state.cliff_tally_at < config.CLIFF_TALLY_SECONDS:
        _render_cliff_tally(time.time())
        if state.lights_out:
            matrix_surface.fill(BLACK)
        return
    if _cv is not None:
        q0 = _cv.get("q_t0") or 0.0
        if q0 and time.time() - q0 < config.CLIFF_QUESTION_LED_SECONDS and _cv["phase"] == "listen":
            _draw_cliff_question(time.time(), q0)
        else:
            _draw_cliff_panels(_cv)
        if state.lights_out:
            matrix_surface.fill(BLACK)
        return
    if state.ff_intro_started_at:
        _draw_ff_intro(time.time())
        if state.lights_out:
            matrix_surface.fill(BLACK)
        return
    if state.medley_results and time.time() < state.medley_results_until:
        _draw_medley_results(time.time())
    elif state.medley_active:
        if not _draw_medley_game(time.time()):
            _draw_medley_banner(time.time())
        _draw_medley_progress(time.time())
    else:
        _draw_hook_words(time.time())
    # After the medley overlays so a hook change's reveal covers them too.
    _apply_board_reveal(time.time())
    if state.lights_out:
        matrix_surface.fill(BLACK)  # admin blackout / after-show dark bed (drivers/blackout_engine.py)
        return
    if state.trivia_confirm_active:
        _draw_trivia_confirm()
    if state.cpu_temp_overlay_active:
        _draw_cpu_temp_overlay()
    if net_health_engine.show_on_panels():
        _draw_net_warning(time.time())


def _render_matrix_canvas_content():
    matrix_surface.fill(BLACK)
    t = time.time()

    from drivers import pitch_demo
    if pitch_demo.active():
        _render_pitch_demo(t)   # Pitch Demo (drivers/pitch_demo.py) owns the panels while it's up
        return

    if state.show_phase != "live":
        # Highest-priority override, ahead of even the board-wipe -- Setup/
        # Countdown/Intro/Outro take over the matrix completely. "live"
        # falls straight through to the normal dispatch below, unchanged.
        _render_show_phase(t)
        return

    if state.show_first_song_pending_at:
        # Show just went live but the first song's transition hasn't fired:
        # hold BLACK so the previous song's board can't flash up (2026-10-26).
        if t - state.show_first_song_pending_at < config.SHOW_FIRST_SONG_BLACK_MAX_SECONDS:
            return
        state.show_first_song_pending_at = 0.0  # safety: never stuck dark

    if state.show_spin_active:
        _render_spin(t)   # mid-show wheel spin (blank while the song fades out)
        return

    if _render_board_wipe(t):
        return

    if not state.now_playing_path and not state.medley_active:
        return   # no song yet -- nothing stale may show before the first one wipes in

    if state.win_sequence_active:
        # A win was just graded (drivers/win_sequence_engine.py is now
        # ducking/playing applause/restoring in the background) -- clear
        # whatever question or answer-reveal was on screen immediately
        # rather than let it run out its normal hold-then-advance cycle,
        # which could otherwise even pull up a BRAND NEW question from the
        # extended queue mid-applause (_render_quiz_stats_or_return's
        # advance_to_next_queued_question() call). This also covers the
        # mystery-teaser-answered-while-still-MODE_DJ case (_render_dj_mode's
        # mystery_live branch), which is otherwise completely unaware of
        # win_sequence_active. win_sequence_engine flips state.mode back to
        # MODE_DJ once intermission starts, so normal DJ-mode rendering (or
        # the intermission countdown) resumes on its own right after.
        state.factoid_choices = []
        state.factoid_question = ""
        state.round_deadline_at = 0.0
        _render_win_celebration(t)
        return

    if state.westminster_active:
        _render_westminster(t)
    elif state.mode == state.MODE_SPACE_INVADERS:
        _render_space_invaders(t)
    elif state.mode == state.MODE_SIMON:
        _render_simon(t)
    elif state.price_game_active and state.price_game_phase == "banner":
        _render_price_banner(t)
    elif state.mode == state.MODE_DJ:
        _render_dj_mode(t)
    else:
        _render_quiz_mode(t)


_preview_src = pygame.Surface((MATRIX_WIDTH, MATRIX_HEIGHT))
_preview_scaled = pygame.Surface((MATRIX_WIDTH * PIXEL_SCALE, MATRIX_HEIGHT * PIXEL_SCALE))
_preview_grid = pygame.Surface(_preview_scaled.get_size(), pygame.SRCALPHA)
_preview_grid.fill((0, 0, 0, 0))
for _i in range(MATRIX_WIDTH):
    _preview_grid.fill((5, 0, 0, 255), (_i * PIXEL_SCALE, 0, GAP, _preview_grid.get_height()))
for _j in range(MATRIX_HEIGHT):
    _preview_grid.fill((5, 0, 0, 255), (0, _j * PIXEL_SCALE, _preview_grid.get_width(), GAP))

_DRM_DIR = "/sys/class/drm"
_preview_checked_at = -1e9
_preview_on = True
_tv_board_up = [False]   # the TV board window is being fed (graphics/tv_view.py)


def _preview_visible():
    """True if a screen is plugged in (any HDMI/DSI connector reports
    "connected"), re-checked every few seconds so plugging a monitor in
    brings the preview back on its own. Always True off the Pi (no DRM
    sysfs, e.g. the Windows dev box) or with config.SIMULATOR_SKIP_WHEN_HEADLESS
    off."""
    global _preview_checked_at, _preview_on
    now = time.monotonic()
    if now - _preview_checked_at < 5.0:
        return _preview_on
    _preview_checked_at = now
    visible = True
    if config.SIMULATOR_SKIP_WHEN_HEADLESS and os.path.isdir(_DRM_DIR):
        visible = False
        for name in os.listdir(_DRM_DIR):
            if "-" not in name or "Writeback" in name:
                continue
            try:
                with open(os.path.join(_DRM_DIR, name, "status")) as f:
                    if f.read().strip() == "connected":
                        visible = True
                        break
            except OSError:
                pass
    if visible != _preview_on:
        print(f"[CANVAS] Desktop preview {'ON (monitor connected)' if visible else 'OFF (no monitor -- LED panels unaffected)'}.")
        _preview_on = visible
    return visible


def render_led_grid():
    # Physical rig: matrix_surface is fully drawn by this point (called
    # right after update_matrix_canvas() in main.py's loop) -- fire it at
    # the real panels over UDP. Everything below this line is only the
    # on-screen simulator window.
    led_bridge.send_frame(matrix_surface)
    # The Remote page's TV preview (graphics/tv_live.py): only does work while someone is watching.
    from graphics import tv_live
    tv_live.capture(matrix_surface)

    # 2026-10-08 CPU survey: the preview below was ~80% of the app's CPU
    # while drawn to a desktop with no monitor attached. Skip it entirely
    # when headless -- the real panels were already fed on the line above.
    from graphics import tv_view
    if not _preview_visible():
        if _tv_board_up[0]:          # screen unplugged: close the TV board (2026-12-07)
            _tv_board_up[0] = False
            from graphics import rig_feed
            rig_feed.stop_viewer()
        return

    if config.PRACTICE_RIG or (tv_view.enabled() and not config.DEMO_MODE and sys.platform.startswith("linux")):
        # The full TV board (practice rigs; the real rig's TV view, graphics/tv_view.py) instead of
        # the old panels-only preview window.
        from graphics import rig_feed
        _tv_board_up[0] = True
        rig_feed.send(matrix_surface)
        return
    if _tv_board_up[0]:              # TV view just switched off (tv_view.set_enabled closed the window)
        _tv_board_up[0] = False

    screen.fill((5, 0, 0))
    # Same picture as the old per-pixel get_at()/draw.rect() loop (4.1ms ->
    # 0.09ms per frame on the Pi): unlit pixels take RED_OFF, every pixel
    # becomes a PIXEL_SCALE block, and a prebuilt grid paints the GAP seams.
    _preview_src.blit(matrix_surface, (0, 0))
    pixels = pygame.PixelArray(_preview_src)
    pixels.replace(BLACK, RED_OFF)
    del pixels
    pygame.transform.scale(_preview_src, _preview_scaled.get_size(), _preview_scaled)
    screen.blit(_preview_scaled, (0, 0))
    screen.blit(_preview_grid, (0, 0))

    # Physical panel seam overlay -- one border per real 32x16 panel.
    seam_color = (80, 0, 0)
    for px, py, pw, ph in PANELS.values():
        rect = (px * PIXEL_SCALE, py * PIXEL_SCALE, pw * PIXEL_SCALE, ph * PIXEL_SCALE)
        pygame.draw.rect(screen, seam_color, rect, 1)

    overlay_panel.render(screen, time.time())

    pygame.display.flip()

    # Secondary HDMI fullscreen fallback canvas (Feature Update): an
    # independent second pygame window mirroring the same matrix_surface
    # raster this function just drew to the primary simulator, scaled up
    # for an external monitor/projector. No-op if it was never opened
    # (config.SECONDARY_CANVAS_ENABLED False, or only one monitor detected
    # and config.SECONDARY_CANVAS_SHOW_ON_SINGLE_MONITOR is False).
    secondary_canvas.render(matrix_surface)
