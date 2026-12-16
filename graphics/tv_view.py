# graphics/tv_view.py
"""TV view on the real rig (2026-12-07, operator): the practice rig's full-screen board
(graphics/rig_view.py: LED panels, marquee bulbs, outline strip, button lights) on whatever screen is
plugged into the Pi's HDMI, while the real board runs as normal. Nothing else changes -- unlike
practice_rig.json, which also switches off the kill / blackout / recovery buttons.

On by default; the Setup page's "TV view" box turns it off (tv_view.json next to config.py). It only
draws while a screen is connected (graphics/matrix_canvas.py::_preview_visible()); unplugging the
screen, or switching it off here, closes the board window.
"""
import json
import os

import config

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tv_view.json")
_enabled = None


def enabled():
    """The TV board is wanted (practice rigs always draw it)."""
    global _enabled
    if config.PRACTICE_RIG:
        return True
    if _enabled is None:
        try:
            with open(PATH, "r", encoding="utf-8") as f:
                _enabled = bool(json.load(f).get("enabled", True))
        except (FileNotFoundError, ValueError, AttributeError):
            _enabled = True
    return _enabled


def set_enabled(on):
    global _enabled
    _enabled = bool(on)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"enabled": _enabled}, f)
    os.replace(tmp, PATH)
    print(f"[TV VIEW] {'On' if _enabled else 'Off'} (Setup page).")
    if not _enabled:
        from graphics import rig_feed
        rig_feed.stop_viewer()
    return _enabled
