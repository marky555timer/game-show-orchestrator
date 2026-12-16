# graphics/rig_feed.py
"""Show-app side of the practice rig's TV view (2026-11-11, config.PRACTICE_RIG).

Starts graphics/rig_view.py as its own process and sends it what to draw,
config.RIG_VIEW_FPS times a second, as one small UDP datagram on localhost:
the LED matrix (one bit per LED, the same "any red = lit" rule
drivers/led_bridge.py uses), the marquee's pixel buffer, the outline strip's
current look and the four button lights. Sending costs well under a
millisecond; the drawing and the slow screen updates happen in the other
process, so the show loop never waits for the TV.

graphics/matrix_canvas.py::render_led_grid() calls send() once per frame.
"""
import atexit
import json
import os
import socket
import subprocess
import sys
import time

import numpy as np
import pygame

import config
from state import state
from drivers import accent_engine, simon_hardware, wled_engine
from graphics import rig_view

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
_sock.setblocking(False)
_addr = ("127.0.0.1", config.RIG_VIEW_PORT)
_proc = None
_spawned_at = -1e9
_last_send = 0.0


# 2026-12-11: the TV was switched on mid-show and the board window opened within a few seconds
# of the HDMI port reporting "connected" -- while the compositor/kanshi were still bringing
# the screen up (and switching it to 1080p). That window drew a frame or two and then
# froze for good; a window opened a minute later was fine. So wait for the screen to settle.
_SETTLE_S = 8.0
_want_since = 0.0


def _ensure_viewer(mono):
    """Starts the TV window process, and again if it ever dies (at most every 10 s)."""
    global _proc, _spawned_at, _want_since
    if _proc is not None and _proc.poll() is None:
        return
    if not _want_since:
        _want_since = mono
    if mono - _want_since < _SETTLE_S:
        return
    if _proc is not None and config.DEMO_MODE:
        # Demo (2026-12-02): the board was closed (Esc) -- that ends the demo, app and all
        from state import state
        if not state.shutdown_requested:
            print("[RIG VIEW] Demo board closed -- shutting the demo down.")
            state.shutdown_reason = "demo board closed"
            state.shutdown_requested = True
        return
    if mono - _spawned_at < 10.0:
        return
    _spawned_at = mono
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.bind(_addr)
    except OSError:
        return   # a window from before an in-place app restart is still up and listening
    finally:
        probe.close()
    try:
        _proc = subprocess.Popen([sys.executable, "-u", "-m", "graphics.rig_view"], cwd=_ROOT)
        print(f"[RIG VIEW] Practice-board window started (pid {_proc.pid}).")
    except Exception as e:
        print(f"[RIG VIEW] Could not start the practice-board window: {e}")


def _stop_viewer():
    if _proc is not None and _proc.poll() is None:
        _proc.terminate()


atexit.register(_stop_viewer)


def stop_viewer():
    """The real rig's TV view (graphics/tv_view.py) was switched off or its screen unplugged: close the
    board window -- also one left over from before an in-place app restart (not our child then)."""
    global _proc, _spawned_at, _want_since
    _want_since = 0.0          # a screen plugged back in settles again before the window opens
    if config.PRACTICE_RIG:
        return
    running = _proc is not None and _proc.poll() is None
    _stop_viewer()
    _proc = None
    _spawned_at = -1e9
    if sys.platform.startswith("linux"):
        try:
            subprocess.run(["pkill", "-f", "[g]raphics.rig_view"], timeout=3)
        except Exception:
            pass
    if running:
        print("[RIG VIEW] TV board window closed.")


def _question_up():
    """A question (or its answer reveal) is on screen: the TV board must not
    twinkle (config.RIG_FLARES_*), since a twinkle can read as a hint."""
    if state.mode != state.MODE_DJ or state.price_game_active or state.mystery_active:
        return True
    return bool(state.factoid_choices and (not state.quiz_locked
                or time.time() - state.quiz_graded_at < config.QUIZ_TF_CORRECTION_HOLD_SECONDS))


def _edge_mode(now):
    """Which marquee edge effect is running, for the TV board's flares
    (config.RIG_FLARES_*): "wipe" (the get-ready band, the song-change wipes),
    "chase" (the correct-answer chase), "sheen" (a question is open and the lit
    answer panels shimmer), else "" -- and with "" the board draws no flares."""
    try:
        # Show open: star flares on the moving bulbs of the outer-ring chase (before "Let's Play" cuts in).
        if (state.show_phase == "intro" and not state.show_wheel_started_at
                and now - state.show_phase_started_at < config.SHOW_INTRO_LETS_PLAY_AT_SECONDS):
            return "intro"
        # The white line that zooms across as the GET READY banner arrives (only its first
        # moments: the banner's own dancing title strip afterwards must not flare).
        if state.announcement_banner_from <= now < state.announcement_banner_from + 1.2 \
                and state.announcement_banner_text_override == "GET READY":
            return "wipe"
        start = state.marquee_transition_start
        if start:
            end = max(state.marquee_reveal_at, start + config.MARQUEE_TRANSITION_SECONDS) \
                + config.TRANSITION_REVEAL_SECONDS * 2.0
            if start - 0.2 <= now < end:
                return "wipe"
        if wled_engine._graded_round_celebration():
            return "chase"
        if state.factoid_choices and not state.quiz_locked:
            return "sheen"
    except Exception:
        pass
    return ""


def _tv_video():
    """Which full-screen clip the TV should play over the board, and where (graphics/tv_video.py).
    2026-12-14: the Simon intro title card, in step with simon.wav."""
    try:
        if state.mode == state.MODE_SIMON and state.simon_phase == "intro":
            from drivers import simon_intro_show
            if simon_intro_show.available():
                return {"clip": "simon_intro", "el": round(time.time() - state.simon_intro_started_at, 3),
                        "paused": bool(state.blackout_active or state.show_paused)}
    except Exception:
        pass
    return None


def send(matrix_surface):
    global _last_send
    mono = time.monotonic()
    if mono - _last_send < 1.0 / max(1, config.RIG_VIEW_FPS) - 0.004:
        return
    _last_send = mono
    _ensure_viewer(mono)
    red = pygame.surfarray.pixels_red(matrix_surface)
    lit = np.asarray(red) > 0
    del red
    try:
        from drivers import cliffhanger_engine
        _sock.sendto(rig_view.pack(lit, wled_engine._pixels, dict(accent_engine.view_state(), question=_question_up(), edge=_edge_mode(time.time()),
                                                                   cliff=cliffhanger_engine.view(),
                                                                   intro=state.show_phase == "intro" and state.show_intro_waiting,
                                                                   tvvid=_tv_video()),
                                   simon_hardware.led_states()), _addr)
    except OSError:
        pass   # window not up yet / buffer full: the next frame replaces this one


def screen_status():
    """Setup page / remote "TV picture" line (2026-12-12): is a screen plugged in, is the board
    window open, and did its self-check (graphics/rig_view.py) see its picture on the screen."""
    from graphics import matrix_canvas
    st = {"connected": bool(matrix_canvas._preview_on), "window": False, "ok": None,
          "settling": False, "size": None}
    try:
        with open(rig_view.STATUS_PATH) as f:
            d = json.load(f)
        os.kill(int(d["pid"]), 0)                      # that window is still running
        st.update(window=True, ok=d.get("ok"), size=d.get("size"))
    except Exception:
        pass
    if st["connected"] and not st["window"] and _want_since:
        st["settling"] = True                          # screen just appeared: opening shortly
    return st


def restart_viewer():
    """RESTART TV PICTURE: what pulling and replugging the HDMI cable did -- close the board window;
    it reopens on its own a few seconds later (after the settle wait)."""
    global _want_since
    stop_viewer()
    try:
        os.remove(rig_view.STATUS_PATH)
    except OSError:
        pass
    _want_since = time.monotonic()
    print("[RIG VIEW] TV picture restarted (Setup page / remote).")
