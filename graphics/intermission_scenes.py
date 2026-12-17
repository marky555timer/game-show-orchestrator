"""More TRIVIACADE intermission scenes (2026-12-17).

Operator: intermissions and the gaps between games are most of the night, so panels 1-4 need more to
rotate through -- some recycled, some new. Each scene is f(t) -> a 32x64 on/off picture for t in
0..SCENE_SECONDS (graphics/triviacade_intermission.py rotates, fades and draws them). Rows 0-15 are the
top strip (panels 1+2) and must read on their own; rows 16-31 are panels 3+4.

NEW:
  BOUNCER   -- TRIVIA/CADE bounces round the four panels leaving a trail; a corner hit flashes.
  FIREWORKS -- rockets climb from the bottom and burst; the word lights up in the last seconds.
  BRICKS    -- a ball and paddle knock the letters of the word out one by one, then it rebuilds.
  SLOTS     -- ten reels spin and stop left to right on T-R-I-V-I-A-C-A-D-E; JACKPOT and coins.
  SKYLINE   -- night city with flickering windows, searchlights, the word as a neon sign.
  DISCO     -- a mirror ball turns on panels 3+4 throwing light spots; the word pulses on the beat.
  RAIN      -- the letters drop into place through a storm; lightning at the end.
RECYCLED (Technical Dreams effects, 64x32, with the word cut into them):
  PLASMA, TUNNEL, STARS, FIRE.
"""
import math

import numpy as np
import pygame

from graphics.technical_dreams import (
    text_mask, _stamp, draw_line, disc, dither, plot, hash01, draw_box, _grid,
    td_plasma, td_tunnel, td_starfield, td_fire,
)

H, W = 32, 64
WORD = "TRIVIACADE"


def _letters(word=WORD, y=4, width=W):
    masks = [text_mask(c, tight=True) for c in word]
    total = sum(m.shape[1] for m in masks) + (len(masks) - 1)
    x = (width - total) // 2
    out = []
    for m in masks:
        out.append((m, x, y))
        x += m.shape[1] + 1
    return out


_LET = _letters()


def _word(y=4, upto=None, dy=None):
    m = np.zeros((H, W), bool)
    for k, (lm, x, _y) in enumerate(_LET):
        if upto is not None and k >= upto:
            break
        _stamp(m, lm, x, y + (dy(k) if dy else 0))
    return m


def _grow(m, r=1):
    """Dilate a mask by r pixels (square)."""
    out = m.copy()
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            if dx or dy:
                out |= np.roll(np.roll(m, dy, 0), dx, 1)
    return out


_THIN = None


def _cut_in(bg, word, thin=True):
    """The word on top of a busy background: the background thinned to a light texture on the top
    strip, a dark halo round the letters, the letters lit."""
    global _THIN
    if thin:
        if _THIN is None:
            _THIN = np.zeros((H, W), bool)
            _THIN[16:] = True
            _THIN[:16] = dither(np.full((16, W), 0.2, np.float32))
        bg = bg & _THIN
    return (bg & ~_grow(word, 1)) | word


def _text(s, x, y, m=None):
    m = np.zeros((H, W), bool) if m is None else m
    _stamp(m, text_mask(s), x, y)
    return m


def _centred(s, y, m=None):
    tm = text_mask(s)
    return _text(s, (W - tm.shape[1]) // 2, y, m)


class _Sim:
    """Per-scene state for the stepped simulations; restarts when the scene does."""
    def __init__(self):
        self.t = None

    def fresh(self, t):
        if self.t is None or t < self.t - 0.01:
            self.t = 0.0
            return True
        return False


# ------------------------------------------------------------------ BOUNCER
_TR = text_mask("TRIVIA")
_CA = text_mask("CADE")
_bw = max(_TR.shape[1], _CA.shape[1])
_BLOCK = np.zeros((16, _bw + 2), bool)
_stamp(_BLOCK, _TR, (_bw + 2 - _TR.shape[1]) // 2, 0)
_stamp(_BLOCK, _CA, (_bw + 2 - _CA.shape[1]) // 2, 8)


def _bounce_pos(t):
    bw, bh = _BLOCK.shape[1], _BLOCK.shape[0]
    sx, sy = W - bw, H - bh
    x = (t * 9.0 + 3) % (2 * sx)
    y = (t * 6.5 + 5) % (2 * sy)
    x = x if x <= sx else 2 * sx - x
    y = y if y <= sy else 2 * sy - y
    return x, y, sx, sy


def scene_bouncer(t):
    m = np.zeros((H, W), bool)
    x, y, sx, sy = _bounce_pos(t)
    _stamp(m, _BLOCK, int(x), int(y))
    # wall hits: a frame of light down the wall that was hit
    if int(x) <= 0:
        m[:, 0] = True
    if int(x) >= sx - 1:
        m[:, W - 1] = True
    if int(y) <= 0:
        m[0, :] = True
    if int(y) >= sy - 1:
        m[H - 1, :] = True
    corner = (int(x) <= 1 or int(x) >= sx - 2) and (int(y) <= 1 or int(y) >= sy - 2)
    if corner and int(t * 10) % 2 == 0:
        m = ~m
    return m


# ------------------------------------------------------------------ FIREWORKS
def _rocket(k):
    """Launch time, x, burst height, size for rocket k."""
    return k * 0.33 + hash01(k, 1) * 0.25, 6 + hash01(k, 2) * 52, 5 + hash01(k, 3) * 16, 9 + hash01(k, 4) * 9


def scene_fireworks(t):
    m = np.zeros((H, W), bool)
    for k in range(28):
        t0, x, by, size = _rocket(k)
        rise = 0.9
        u = t - t0
        if u < 0 or u > rise + 2.2:
            continue
        if u < rise:
            y = H - 1 - (H - 1 - by) * (u / rise) ** 0.7
            plot(m, [x, x], [y, y + 1])
            if int(u * 20) % 2:
                plot(m, [x], [y + 2])
            continue
        v = u - rise
        n = 22
        ang = np.arange(n) * 2 * math.pi / n + hash01(k, 5)
        keep = (hash01(k, 6) + np.arange(n) * 0.37) % 1.0 > v / 2.2
        for f in (1.0, 0.8):            # each spark with a short tail behind it
            r = size * (1 - math.exp(-v * 3)) * f
            px = x + np.cos(ang) * r
            py = by + np.sin(ang) * r * 0.8 + 6 * v * v
            plot(m, px[keep], py[keep])
        if v < 0.15:
            m |= disc(H, W, x, by, 2.5)
    if t > 6.0:
        word = _word(4)
        on = t > 6.6 or int(t * 12) % 2 == 0
        if on:
            m = _cut_in(m, word)
    return m


# ------------------------------------------------------------------ BRICKS
_bk = _Sim()


def scene_bricks(t):
    s = _bk
    if s.fresh(t):
        s.x, s.y, s.vx, s.vy = 32.0, 24.0, 26.0, -24.0
        s.alive = [True] * len(_LET)
        s.hit_at = [None] * len(_LET)
        s.paddle = 32.0
    dt = 1 / 60.0
    while s.t < t:
        s.t += dt
        s.x += s.vx * dt
        s.y += s.vy * dt
        if s.x < 1 or s.x > W - 2:
            s.vx = -s.vx
            s.x = min(max(s.x, 1), W - 2)
        if s.y < 1:
            s.vy = abs(s.vy)
        # paddle at row 29 follows the ball (a little late)
        s.paddle += (s.x - s.paddle) * min(1.0, dt * 6)
        if s.vy > 0 and s.y >= 28 and abs(s.x - s.paddle) <= 6:
            s.vy = -abs(s.vy)
            s.vx += (s.x - s.paddle) * 1.5
            s.vx = max(-34, min(34, s.vx))
        if s.y > H - 1:
            s.y, s.vy = 26.0, -abs(s.vy)
        # letters are bricks on rows 4-10
        if 3 <= s.y <= 11:
            for k, (lm, lx, ly) in enumerate(_LET):
                if s.alive[k] and lx - 1 <= s.x <= lx + lm.shape[1]:
                    s.alive[k] = False
                    s.hit_at[k] = s.t
                    s.vy = -s.vy
                    break
        # rebuild once they are all gone (or late in the scene)
        if not any(s.alive) or s.t > 8.2:
            for k in range(len(_LET)):
                if not s.alive[k] and s.t - (s.hit_at[k] or 0) > 0.4:
                    s.alive[k] = True
                    s.hit_at[k] = None
                    break
    m = np.zeros((H, W), bool)
    for k, (lm, lx, ly) in enumerate(_LET):
        if s.alive[k]:
            _stamp(m, lm, lx, ly)
        elif s.hit_at[k] is not None and t - s.hit_at[k] < 0.35:
            spread = (t - s.hit_at[k]) * 20
            cx = lx + lm.shape[1] / 2
            plot(m, [cx - spread, cx + spread, cx, cx], [7, 7, 7 - spread / 2, 7 + spread / 2])
    m[1, :] = True
    m[:, 0] = m[:, W - 1] = True
    draw_box(m, int(s.x) - 1 + 0, int(s.y), 2, 2, fill=True)
    m[30, int(s.paddle) - 5:int(s.paddle) + 6] = True
    m[31, int(s.paddle) - 4:int(s.paddle) + 5] = True
    return m


# ------------------------------------------------------------------ SLOTS
_ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZ7*$"


def scene_slots(t):
    m = np.zeros((H, W), bool)
    for k, (lm, lx, ly) in enumerate(_LET):
        stop = 1.6 + k * 0.45
        w = lm.shape[1]
        if t < stop:
            # spinning reel: symbols scroll down through the window
            speed = 26.0
            off = (t * speed + hash01(k) * 40) % 9
            for j in range(-1, 2):
                ch = _ALPHA[int(hash01(k, int(t * speed / 9) + j) * len(_ALPHA))]
                gm = text_mask(ch, tight=True)
                _stamp(m, gm[:, :w] if gm.shape[1] >= w else gm, lx, int(ly - 9 * j + off - 4))
        else:
            settle = t - stop
            bounce = int(round(2 * math.exp(-settle * 9) * math.cos(settle * 30)))
            _stamp(m, lm, lx, ly + bounce)
    m[0:3, :] = False
    m[12:, :] = False
    # the window frame
    m[2, 1:63] = True
    m[13, 1:63] = True
    for k, (lm, lx, ly) in enumerate(_LET[:-1]):
        nx = lx + lm.shape[1]
        if t < 1.6 + k * 0.45:
            m[3:13, nx] = True
    # lower panels: bulbs chasing round, then JACKPOT and coins
    done = 1.6 + (len(_LET) - 1) * 0.45 + 0.4
    for i in range(0, W, 3):
        on = (i // 3 + int(t * (14 if t > done else 6))) % 2 == 0
        if on:
            m[16, i] = m[31, W - 1 - i] = True
    if t > done:
        if int((t - done) * 4) % 2 == 0:
            _centred("JACKPOT!", 18, m)
        for c in range(12):
            ph = (t - done) * 1.3 + hash01(c, 9)
            cy = 17 + (ph % 1.0) * 16
            cx = 4 + hash01(c, 8) * 56
            m |= disc(H, W, cx, cy, 1.2)
    else:
        _centred("SPIN!", 20, m) if int(t * 3) % 2 == 0 else None
    return m


# ------------------------------------------------------------------ SKYLINE
_BUILD = []
x = 0
while x < W:
    bw = 4 + int(hash01(x, 11) * 6)
    bh = 5 + int(hash01(x, 12) * 11)
    _BUILD.append((x, bw, bh))
    x += bw + (1 if hash01(x, 13) > 0.6 else 0)


_CITY = np.zeros((H, W), bool)
_wins = []
for _bx, _bw, _bh in _BUILD:
    _CITY[H - _bh:H, _bx:_bx + _bw] = True
    for _wy in range(H - _bh + 2, H - 1, 2):
        for _wx in range(_bx + 1, min(W, _bx + _bw - 1), 2):
            _wins.append((_wy, _wx, hash01(_wx, _wy) * 3))
_WINDOWS = tuple(np.array(c) for c in zip(*_wins))


def scene_skyline(t):
    m = np.zeros((H, W), bool)
    # stars and moon
    for k in range(22):
        sx, sy = int(hash01(k, 20) * W), int(hash01(k, 21) * 22)
        if (hash01(k, 22) + t * 0.7) % 1.0 > 0.15:
            m[sy, sx] = True
    moon = disc(H, W, 56, 18, 3.2) & ~disc(H, W, 57.6, 17, 3.0)
    m |= moon
    # searchlights from behind the city
    yy, xx = _grid(H, W)
    for k, base in enumerate((14, 44)):
        a = math.sin(t * (0.6 + 0.2 * k) + k * 2) * 0.7
        dx, dy = xx - base, yy - 32
        ang = np.arctan2(dx, -dy)
        beam = (np.abs(ang - a) < 0.07) & (yy < 30)
        m |= beam & dither(np.clip(1 - (32 - yy) / 40.0, 0.1, 0.6))
    # buildings, solid, with windows flickering
    m |= _CITY
    wy, wx, wph = _WINDOWS
    dark = ((np.sin((wx * 7 + wy) * 12.9898 + np.floor(t * 1.5 + wph) * 78.233) * 43758.5453) % 1.0) < 0.45
    m[wy[dark], wx[dark]] = False
    # the neon sign on the top strip: flickers on, then holds with the odd stutter
    word = _word(4)
    lit = []
    for k in range(len(_LET)):
        start = 0.6 + k * 0.25
        flick = t > start + 0.3 or (t > start and int(t * 25 + k) % 3 == 0)
        if t > 7.5 and hash01(k, int(t * 8)) < 0.08:
            flick = False
        lit.append(flick)
    sign = np.zeros((H, W), bool)
    for k, (lm, lx, ly) in enumerate(_LET):
        if lit[k]:
            _stamp(sign, lm, lx, ly)
    m[:16] &= ~_grow(word, 1)[:16]
    m |= sign
    draw_box(m, _LET[0][1] - 3, 1, _LET[-1][1] + _LET[-1][0].shape[1] - _LET[0][1] + 6, 13)
    return m


# ------------------------------------------------------------------ DISCO
def scene_disco(t):
    m = np.zeros((H, W), bool)
    yy, xx = _grid(H, W)
    cx, cy, r = 32.0, 23.5, 7.5
    ball = np.hypot(xx - cx, yy - cy) <= r
    # facets: latitude rows + longitude columns that turn
    lat = np.floor((yy - cy) / 2.0)
    lon = np.floor(((np.arcsin(np.clip((xx - cx) / r, -1, 1)) + t * 1.4) / 0.35))
    facet = ((lat + lon) % 2 == 0)
    shade = np.clip(1.1 - np.hypot(xx - cx + 3, yy - cy + 3) / (r * 1.6), 0.15, 1)
    m |= ball & facet & dither(shade)
    # string to the ceiling of panel 3/4's row
    m[16:int(cy - r), int(cx)] = True
    # light spots flying round the room (both rows)
    for k in range(16):
        a = t * (0.9 + 0.1 * (k % 3)) + k * 2 * math.pi / 16
        sx = cx + math.cos(a) * (20 + 9 * hash01(k, 30))
        sy = 15 + math.sin(a * 1.3) * 13
        if (int(t * 8) + k) % 5:
            plot(m, [sx, sx + 1], [sy, sy])
    # the word, punching on every beat (0.5 s)
    beat = (t % 0.5) / 0.5
    word = _word(4, dy=lambda k: -1 if beat < 0.15 else 0)
    m[:16] &= ~_grow(word, 1)[:16]
    m |= word
    if beat < 0.1:
        m[0, :] = m[15, :] = True
    return m


# ------------------------------------------------------------------ RAIN
_RAIN = (np.array([hash01(k, 40) * (W + 16) for k in range(30)]),
         np.array([1.4 + hash01(k, 41) * 0.6 for k in range(30)]),
         np.array([hash01(k, 42) for k in range(30)]))


def scene_rain(t):
    m = np.zeros((H, W), bool)
    # rain streaks, slanted
    ph = (t * _RAIN[1] + _RAIN[2]) % 1.0
    y = -4 + ph * (H + 6)
    x = _RAIN[0] - ph * 12
    for j in range(4):                                  # 4-pixel slanted streaks
        plot(m, x - j / 3.0, y + j)
    sp = y > H - 3
    plot(m, np.concatenate([x[sp] - 2, x[sp] + 1]), np.full(2 * int(sp.sum()), H - 2))   # splashes
    # puddle line
    m[H - 1, :] = True
    # letters drop into place one by one (random order), each with a little bounce
    order = sorted(range(len(_LET)), key=lambda k: hash01(k, 43))
    word = np.zeros((H, W), bool)
    for rank, k in enumerate(order):
        lm, lx, ly = _LET[k]
        start = 0.4 + rank * 0.45
        u = t - start
        if u < 0:
            continue
        fall = 0.45
        if u < fall:
            y = -8 + (ly + 8) * (u / fall) ** 2
        else:
            v = u - fall
            y = ly - 2.5 * math.exp(-v * 6) * abs(math.sin(v * 14))
        _stamp(word, lm, lx, int(round(y)))
    m[:16] &= ~_grow(word, 1)[:16]
    m |= word
    # lightning near the end: a jagged bolt and a flash
    if 7.6 < t < 8.3:
        rng = np.random.RandomState(int(t * 6))
        x, y = 10 + rng.rand() * 44, 0
        while y < H:
            nx, ny = x + rng.uniform(-4, 4), y + rng.uniform(3, 6)
            draw_line(m, x, y, nx, ny)
            x, y = nx, ny
        if 7.6 < t < 7.75:
            m = ~m
    return m


# ------------------------------------------------------------------ recycled Technical Dreams effects
_SURF = None
_OFF = 200


def _td(fn, t, seed=0.0):
    """Runs a Technical Dreams effect at 64x32 and returns it as a mask."""
    global _SURF
    if _SURF is None:
        # drawn at (OFF, OFF) on a private surface: the effects keep state keyed by their rect's
        # position, so this never shares (or clashes in size with) a panel's own copy
        _SURF = pygame.Surface((W + _OFF, H + _OFF))
    _SURF.fill((0, 0, 0))
    fn(_SURF, (_OFF, _OFF, W, H), t, seed)
    return pygame.surfarray.pixels_red(_SURF)[_OFF:_OFF + W, _OFF:_OFF + H].T > 0


def scene_plasma(t):
    bg = _td(td_plasma, t * 0.8, 3.0)
    return _cut_in(bg, _word(4, dy=lambda k: int(round(1.5 * math.sin(t * 3 - k * 0.6)))))


def scene_tunnel(t):
    bg = _td(td_tunnel, t, 1.0)
    reveal = min(len(_LET), int(t / 0.3))
    return _cut_in(bg, _word(4, upto=reveal))


def scene_stars(t):
    bg = _td(td_starfield, t * 1.6, 2.0) | _td(td_starfield, t * 1.6 + 1.4, 2.0)
    zoom = min(1.0, t / 2.0)
    word = _word(4) if zoom >= 1 else _word(4) & dither(np.full((H, W), zoom, np.float32))
    m = _cut_in(bg, word)
    # a shooting star now and then
    ph = (t % 3.3) / 0.8
    if ph < 1:
        draw_line(m, 64 - ph * 70, 18 + ph * 8, 70 - ph * 70, 16 + ph * 8)
    return m


_fs = _Sim()


def scene_fire(t):
    from graphics.technical_dreams import _fire_step
    s = _fs
    word = _word(8)
    if s.fresh(t):
        s.heat = np.zeros((H + 2, W), np.float32)
        s.rng = np.random.RandomState(5)
    steps = 0
    while s.t < t and steps < 8:
        s.t += 0.05
        steps += 1
        _fire_step(s.heat, s.rng, cool=0.06)
        lit = np.zeros((H + 2, W), bool)
        lit[:H] = word & (s.rng.rand(H, W) > 0.55)
        s.heat[lit] = 1.15                       # the letters are burning
    if t - s.t > 1:
        s.t = t
    m = dither(np.clip(s.heat[:H] - 0.05, 0, 1))
    return (m & ~_grow(word, 1)) | word


NEW_SCENES = (scene_bouncer, scene_fireworks, scene_bricks, scene_slots, scene_skyline, scene_disco, scene_rain)
RECYCLED_SCENES = (scene_plasma, scene_tunnel, scene_stars, scene_fire)
