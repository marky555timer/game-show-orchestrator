"""drivers/host_spot_engine.py
Host spotlight (2026-12-15, operator): the Rockville uplight at DMX 145 (fixture 10,
config.HOST_SPOT_FIXTURE) is no longer an uplight -- it is the host's spotlight. Any button on the
gamepad toggles it: it fades up to white while the host talks, and fades out again on the next press.

The show's looks never touch it (drivers/dmx_driver.py::set_fixture skips this fixture); apply()
writes its block straight into each DMX frame, the same way drivers/dmx_head.py does. The after-show
dark bed (state.lights_out) leaves it as the host set it; the admin BLACKOUT button turns it off.
"""
import time
import config
from state import state

_on = False
_from = 0.0          # level when the last toggle happened
_at = 0.0            # time.monotonic() of the last toggle


def _base():
    return 1 + (int(config.HOST_SPOT_FIXTURE) - 1) * config.DMX_FIXTURE_CHANNELS


def is_spot_channel(index):
    """drivers/dmx_driver.py: fixture `index` is the spotlight -- the looks must leave it alone."""
    return config.HOST_SPOT_ENABLED and index == int(config.HOST_SPOT_FIXTURE)


def is_on():
    return _on


def level(now=None):
    """0.0-1.0, eased between the level at the last toggle and the target."""
    now = time.monotonic() if now is None else now
    dur = config.HOST_SPOT_FADE_UP_SECONDS if _on else config.HOST_SPOT_FADE_DOWN_SECONDS
    p = 1.0 if dur <= 0 else min(1.0, max(0.0, (now - _at) / dur))
    p = p * p * (3 - 2 * p)                    # smoothstep: soft start, soft landing
    target = 1.0 if _on else 0.0
    return _from + (target - _from) * p


def set_on(on, why=""):
    global _on, _from, _at
    on = bool(on)
    if on == _on:
        return
    now = time.monotonic()
    _from = level(now)
    _on = on
    _at = now
    print(f"[HOST SPOT] {'Fading UP' if on else 'Fading OUT'} (DMX {_base()}){' -- ' + why if why else ''}.")


def toggle(why="gamepad"):
    set_on(not _on, why)


def apply(frame):
    """Called by drivers/dmx_driver.py::render() for every frame sent (both the normal frame and the
    lights-out one)."""
    if not config.HOST_SPOT_ENABLED:
        return
    if state.blackout_active and _on:
        set_on(False, "admin BLACKOUT")
    base = _base()
    lv = level()
    dim = int(round(255 * float(config.HOST_SPOT_MAX_LEVEL) * lv))
    r, g, b, w = config.HOST_SPOT_RGBW
    values = (dim, r, g, b, w, 0, 0, 0, 0, 0) if dim > 0 else (0,) * 10
    for off, val in enumerate(values):
        if base + off < len(frame):
            frame[base + off] = max(0, min(255, int(val)))
    for off in range(len(values), config.DMX_FIXTURE_CHANNELS):
        if base + off < len(frame):
            frame[base + off] = 0
