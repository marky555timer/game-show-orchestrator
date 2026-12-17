"""drivers/look_rotation.py -- rotating multi-colour up-light looks during a song (2026-12-17).

Operator: one pattern + one colour per song "gets old". So while a song plays (intermission songs
first -- config.DMX_ROTATION_SCOPE), the 7 up lights change to a new pattern AND colour theme every
config.DMX_ROTATION_BARS bars, always on a bar's downbeat, from the song's beat grid
(medley_analysis.json via simon_engine._song_grid). The song's catchy parts (the medley "hooks",
usually the chorus) start a fresh look of their own, from the bolder patterns.

The rig, left to right facing it (photo 2026-12-17): fixture 4 (DMX 49, far-left floor), 5 (65),
2 (17, booth top-left), 1 (1, booth centre on the white front), 3 (33, booth top-right), 6 (81),
7 (97, far-right floor). It is symmetrical, so most patterns are mirror images about fixture 1.
Fixture 10 (DMX 145) is the host's spotlight -- dmx_driver refuses writes to it anyway.

Rules from the operator: this replaces the hand-designed per-song looks, EXCEPT a song whose look
was slowed to half or quarter tempo (state.dmx_speed_div > 1) -- those keep their own look. A song
whose look is "all off" is left alone too.

No beat grid (unanalysed song, or an unsure grid): the same rotation runs off the song's tempo
(state.dj_tempo_period) without bar alignment.
"""
import colorsys
import hashlib
import math
import os

import config
from state import state

# Left-to-right fixture order and each one's mirrored distance from the centre (0 = centre, 1 = edge).
ORDER = (4, 5, 2, 1, 3, 6, 7)
_N = len(ORDER)
_X = [(i - (_N - 1) / 2) / ((_N - 1) / 2) for i in range(_N)]   # -1 .. 1
_D = [abs(x) for x in _X]                                         # 0 centre .. 1 edge
_ZONE = [2, 1, 0, 0, 0, 1, 2]        # 0 = booth trio, 1 = inner curtains, 2 = outer curtains

# Colours as (r, g, b, white, amber, uv) -- the MINIRF4s have real W/A/UV emitters.
_C = {
    "red": (255, 0, 0, 0, 0, 0), "orange": (255, 40, 0, 0, 200, 0), "amber": (120, 30, 0, 0, 255, 0),
    "gold": (255, 110, 0, 0, 180, 0), "yellow": (255, 170, 0, 0, 120, 0), "lime": (110, 255, 0, 0, 0, 0),
    "green": (0, 255, 0, 0, 0, 0), "teal": (0, 255, 120, 0, 0, 0), "cyan": (0, 200, 255, 0, 0, 0),
    "blue": (0, 0, 255, 0, 0, 0), "royal": (40, 0, 255, 0, 0, 80), "purple": (140, 0, 255, 0, 0, 120),
    "violet": (90, 0, 200, 0, 0, 255), "magenta": (255, 0, 200, 0, 0, 0), "pink": (255, 20, 90, 30, 0, 0),
    "white": (0, 0, 0, 255, 0, 0), "warm": (60, 20, 0, 200, 120, 0), "ice": (60, 140, 255, 160, 0, 0),
}

# Colour themes: (name, colours). Zone patterns use them in order: booth, inner, outer.
THEMES = [
    ("Sunset", ("red", "orange", "purple")),
    ("Ocean", ("cyan", "blue", "teal")),
    ("Fire", ("yellow", "orange", "red")),
    ("Miami", ("pink", "teal", "magenta")),
    ("Royal", ("gold", "purple", "royal")),
    ("Ice", ("white", "ice", "blue")),
    ("Jungle", ("lime", "green", "amber")),
    ("Candy", ("magenta", "cyan", "pink")),
    ("Patriot", ("white", "red", "blue")),
    ("Spooky", ("orange", "violet", "green")),
    ("Disco", ("magenta", "gold", "blue")),
    ("Lagoon", ("teal", "violet", "cyan")),
]
_THEME_COLS = [tuple(_C[c] for c in cols) for _, cols in THEMES]


def _mix(a, b, p):
    return tuple(x + (y - x) * p for x, y in zip(a, b))


def _pulse(phase, width=0.35):
    """1 at phase 0 decaying to 0 by `width` (phase in [0, 1))."""
    return max(0.0, 1.0 - phase / width)


# ---- patterns: f(beat, cols) -> list of (level 0-1, colour) per fixture in ORDER ---------------------
# `beat` = beats since this look began (float), 4 beats to a bar.

def _p_zones(b, c):
    """Booth / inner / outer each its own colour, breathing together over two bars."""
    lv = 0.65 + 0.35 * (math.cos(b / 8.0 * 2 * math.pi) + 1) / 2
    return [(lv, c[z]) for z in _ZONE]


def _p_zone_swap(b, c):
    """The three zone colours rotate one zone outward every bar, with a punch on the change."""
    bar = int(b // 4)
    punch = 0.7 + 0.3 * _pulse((b % 4) / 4, 0.5)
    return [(punch, c[(z + bar) % 3]) for z in _ZONE]


def _p_centre_out(b, c):
    """A wave of colour A leaves the booth every bar and rolls out to the curtains over colour B."""
    out = []
    ph = (b % 4) / 4
    for d in _D:
        k = max(0.0, 1.0 - abs(d - ph * 1.3) / 0.35)
        out.append((0.45 + 0.55 * k, _mix(c[1], c[0], k)))
    return out


def _p_edges_in(b, c):
    """The reverse: the curtains fire first and it closes in on the booth, every bar."""
    out = []
    ph = (b % 4) / 4
    for d in _D:
        k = max(0.0, 1.0 - abs((1 - d) - ph * 1.3) / 0.35)
        out.append((0.45 + 0.55 * k, _mix(c[2], c[0], k)))
    return out


def _p_sweep(b, c):
    """A colour sweep crosses the rig left to right each bar, leaving the next colour behind it."""
    bar = int(b // 4)
    ph = (b % 4) / 4
    old, new = c[bar % 3], c[(bar + 1) % 3]
    out = []
    for x in _X:
        edge = (x + 1) / 2
        k = min(1.0, max(0.0, (ph * 1.4 - edge) / 0.25))
        head = max(0.0, 1.0 - abs(ph * 1.4 - edge) / 0.2)
        out.append((0.6 + 0.4 * head, _mix(old, new, k)))
    return out


def _p_beat_step(b, c):
    """Every beat the whole rig steps to the next theme colour, hit hard and decaying."""
    beat = int(b)
    lv = 0.35 + 0.65 * _pulse(b % 1, 0.6)
    col = c[beat % 3]
    return [(lv, col)] * _N


def _p_alternate(b, c):
    """Odd and even lights in two colours, trading places every beat."""
    beat = int(b)
    lv = 0.55 + 0.45 * _pulse(b % 1, 0.5)
    return [(lv, c[(i + beat) % 2]) for i in range(_N)]


def _p_mirror_chase(b, c):
    """Two comets start at the outer curtains, meet at the booth, and bounce back -- once per bar."""
    ph = (b % 4) / 4
    pos = 1 - abs(1 - 2 * ph)          # 0 -> 1 -> 0 over the bar, distance from the edge
    out = []
    for d in _D:
        k = max(0.0, 1.0 - abs((1 - d) - pos) / 0.4)
        out.append((0.2 + 0.8 * k, _mix(c[1], c[0], k)))
    return out


def _p_gradient(b, c):
    """A smooth three-colour gradient across the rig that slowly slides, breathing over two bars."""
    lv = 0.7 + 0.3 * (math.sin(b / 8.0 * 2 * math.pi) + 1) / 2
    shift = b / 16.0
    out = []
    for x in _X:
        p = ((x + 1) / 2 + shift) % 1.0
        seg = p * 3
        i = int(seg) % 3
        out.append((lv, _mix(c[i], c[(i + 1) % 3], seg - int(seg))))
    return out


def _p_rainbow(b, c):
    """A rainbow wave across the rig (ignores the theme), one hue turn every four bars."""
    out = []
    for x in _X:
        h = ((x + 1) / 2 * 0.5 + b / 16.0) % 1.0
        r, g, bl = colorsys.hsv_to_rgb(h, 1.0, 1.0)
        out.append((0.85, (r * 255, g * 255, bl * 255, 0, 0, 0)))
    return out


def _p_strobe_hits(b, c):
    """Chorus energy: the booth holds colour A while the curtains hit colour B on beats 1 and 3,
    colour C on 2 and 4."""
    beat = int(b)
    hit = _pulse(b % 1, 0.45)
    out = []
    for z in _ZONE:
        if z == 0:
            out.append((0.8, c[0]))
        else:
            out.append((0.3 + 0.7 * hit, c[1] if beat % 2 == 0 else c[2]))
    return out


PATTERNS = [
    ("Zones", _p_zones, "calm"), ("Zone swap", _p_zone_swap, "busy"), ("Centre out", _p_centre_out, "busy"),
    ("Edges in", _p_edges_in, "busy"), ("Sweep", _p_sweep, "mid"), ("Beat step", _p_beat_step, "busy"),
    ("Alternate", _p_alternate, "mid"), ("Mirror chase", _p_mirror_chase, "mid"),
    ("Gradient", _p_gradient, "calm"), ("Rainbow", _p_rainbow, "mid"), ("Hits", _p_strobe_hits, "busy"),
]
_BUSY = [i for i, p in enumerate(PATTERNS) if p[2] == "busy"]
_EASY = [i for i, p in enumerate(PATTERNS) if p[2] != "busy"]


# ---- the schedule ---------------------------------------------------------------------------------

_plan = {"path": None, "bounds": [], "looks": []}


def _hooks_for(name):
    try:
        from drivers import simon_engine
        simon_engine._song_grid()                      # refreshes its cached analysis file
        a = simon_engine._grid_cache["data"].get(name) or {}
        hooks = a.get("hooks") or []
        if isinstance(hooks, str):
            import ast
            hooks = ast.literal_eval(hooks)
        return sorted((float(h["start"]), float(h["start"]) + float(h["bars"]) * 4 * 60.0 / float(h["bpm"]))
                      for h in hooks)
    except Exception:
        return []


def _seed(name, k):
    return int(hashlib.md5(f"{name}|{k}".encode("utf-8", "replace")).hexdigest()[:8], 16)


def _build_plan(path, grid, beat_s):
    """Look boundaries (song seconds) and the look for each segment, the same every time this song
    plays (seeded by its file name) but different from song to song."""
    name = os.path.basename(path or "")
    bars = max(4, int(getattr(config, "DMX_ROTATION_BARS", 16)))
    duration = float(getattr(state, "auto_dj_track_duration", 0) or 0) or 600.0
    if grid:
        bpm, first, db = grid
        origin = first + db * beat_s
    else:
        origin = 0.0
    bar_s = beat_s * 4

    def snap(t):        # nearest downbeat at/after t
        return origin + math.ceil((t - origin) / bar_s - 1e-6) * bar_s

    bounds = {0.0}
    t = snap(max(0.0, origin))
    while t < duration:
        bounds.add(round(t, 3))
        t += bars * bar_s
    hooks = _hooks_for(name)
    hook_bounds = set()
    for start, end in hooks:
        s = round(snap(start - bar_s / 2), 3)
        hook_bounds.add(s)
        bounds.add(s)
        e = round(snap(end - bar_s / 2), 3)
        if e < duration:
            bounds.add(e)
    # drop boundaries that would leave a look on for less than 4 bars (hook starts win)
    out = []
    for b in sorted(bounds):
        if out and b - out[-1] < 4 * bar_s - 0.01:
            if b in hook_bounds and out[-1] not in hook_bounds and len(out) > 1:
                out[-1] = b
            continue
        out.append(b)
    looks = []
    prev_p = prev_t = None
    for k, b in enumerate(out):
        in_hook = any(s - 0.01 <= b < e for s, e in hooks)
        r = _seed(name, k)
        pool = _BUSY if in_hook else (_EASY if k % 2 == 0 else list(range(len(PATTERNS))))
        pool = [p for p in pool if p != prev_p] or pool
        p = pool[r % len(pool)]
        tpool = [t2 for t2 in range(len(THEMES)) if t2 != prev_t]
        th = tpool[(r >> 8) % len(tpool)]
        looks.append((p, th))
        prev_p, prev_t = p, th
    return out, looks


def _beat_seconds(grid):
    if grid:
        return 60.0 / grid[0]
    try:
        p = float(state.dj_tempo_period)
    except (TypeError, ValueError):
        p = 0.5
    return p if 0.2 < p < 2.0 else 0.5


def wants(now):
    """Should the rotation own the up lights this frame? (DJ mode is checked by the caller.)"""
    if not getattr(config, "DMX_ROTATION_ENABLED", False):
        return False
    if not state.now_playing_path or not state.now_playing_started_at:
        return False
    if getattr(state, "dmx_speed_div", 1) and state.dmx_speed_div > 1:
        return False                        # operator slowed this song's look -- keep it
    if state.dmx_theme_index == config.DJ_THEME_ALL_OFF_INDEX:
        return False
    scope = getattr(config, "DMX_ROTATION_SCOPE", "intermission")
    if scope == "intermission" and not state.intermission_active:
        return False
    return True


_last = {"seg": None, "changed_at": 0.0, "from": None}
_FADE_BEATS = 1.0


def _render_look(p, th, beat):
    return PATTERNS[p][1](beat, _THEME_COLS[th])


def frame(now):
    """[(fixture, level 0-1, (r, g, b, w, a, uv))] for the 7 up lights now."""
    from drivers import simon_engine
    path = state.now_playing_path
    grid = simon_engine._song_grid()
    beat_s = _beat_seconds(grid)
    if _plan["path"] != path:
        _plan["path"] = path
        _plan["bounds"], _plan["looks"] = _build_plan(path, grid, beat_s)
        _last["seg"] = None
    pos = now - state.now_playing_started_at        # song seconds
    bounds, looks = _plan["bounds"], _plan["looks"]
    k = 0
    for i, b in enumerate(bounds):
        if pos >= b:
            k = i
    p, th = looks[k]
    beat = (pos - bounds[k]) / beat_s
    cur = _render_look(p, th, beat)
    if _last["seg"] != (path, k):
        if _last["seg"] is not None and _last["seg"][0] == path:
            _last["from"] = (looks[k - 1] if k > 0 else None, bounds[k - 1] if k > 0 else 0.0)
            print(f"[LOOKS] {PATTERNS[p][0]} / {THEMES[th][0]} at {pos:.1f}s (look {k + 1}/{len(looks)})")
        else:
            _last["from"] = None
            print(f"[LOOKS] {os.path.basename(path or '')}: {len(looks)} looks; "
                  f"{'beat grid' if grid else 'tempo only'}; starts {PATTERNS[p][0]} / {THEMES[th][0]}")
        _last["seg"] = (path, k)
    # crossfade from the previous look over the first beat, with a small brightness pop
    if _last["from"] and _last["from"][0] and beat < _FADE_BEATS:
        (pp, pth), pb = _last["from"]
        old = _render_look(pp, pth, (pos - pb) / beat_s)
        f = beat / _FADE_BEATS
        pop = 1.0 + 0.25 * (1 - f)
        cur = [(min(1.0, (lo + (ln - lo) * f) * pop), _mix(co, cn, f)) for (lo, co), (ln, cn) in zip(old, cur)]
    return [(fx, lv, col) for fx, (lv, col) in zip(ORDER, cur)]


def render(now, dmx, brightness=1.0):
    for fx, lv, (r, g, b, w, a, u) in frame(now):
        d = int(255 * max(0.0, min(1.0, lv)) * brightness)
        dmx.set_fixture(fx, d, r, g, b, white=w, amber=a, uv=u)
