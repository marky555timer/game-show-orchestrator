"""Song + artist cards on panels 1+2 during an intermission (2026-12-17).

Operator: "at least twice per song during intermission, show name of song and artist. Be creative and
slide those names in and out." The TRIVIACADE scenes keep running underneath (panels 3+4 never stop);
for a few seconds the top strip hands over to the card: the TITLE on the top line, the ARTIST under it.

When: config.NP_CARD_FIRST_AT seconds into the song, again at NP_CARD_SECOND_FRACTION of its length,
and a third time at NP_CARD_THIRD_FRACTION for a song longer than NP_CARD_THIRD_MIN_SECONDS. Each
card holds NP_CARD_HOLD_SECONDS (longer if a long name has to scroll across), with an entrance and
exit animation picked in turn from STYLES, so no two cards in a row arrive the same way:

  slide    -- the title slides in from the left, the artist from the right; out the other way
  drop     -- both lines fall in from above and bounce; they drop out through the floor
  curtain  -- revealed from the centre outward, between two bright edge lines; closes back in
  type     -- typed on letter by letter behind a blinking cursor; slides up and away
  flap     -- split-flap board: every letter flutters through the alphabet and settles; flutters off
  zoom     -- the lines stretch in from a thin bar in the middle and snap to size; squeeze back out
"""
import math

import numpy as np

import config
from graphics.technical_dreams import text_mask, _stamp, hash01

W, H = 64, 16
IN_S, OUT_S = 0.8, 0.7
STYLES = ("slide", "drop", "curtain", "type", "flap", "zoom")
_ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"

_style_turn = [0]
_cards = {}        # (song key, card index) -> style, picked the first time that card shows


def _times(duration):
    first = getattr(config, "NP_CARD_FIRST_AT", 8.0)
    out = [first]
    d = float(duration or 0)
    if d > 0:
        out.append(max(first + 25.0, d * getattr(config, "NP_CARD_SECOND_FRACTION", 0.5)))
        if d > getattr(config, "NP_CARD_THIRD_MIN_SECONDS", 240.0):
            out.append(d * getattr(config, "NP_CARD_THIRD_FRACTION", 0.8))
        out = [x for x in out if x < d - 12.0] or [first]
    else:
        out.append(first + 60.0)
    return out


def _hold(widths):
    base = getattr(config, "NP_CARD_HOLD_SECONDS", 6.0)
    over = max(0, max(widths) - (W - 2))
    return base + over / 14.0          # a long name scrolls across at ~14 px/s


def _line_x(width, p_hold):
    """x of a line during the hold: centred if it fits, else it scrolls end to end (with pauses)."""
    if width <= W - 2:
        return (W - width) // 2
    q = min(1.0, max(0.0, (p_hold - 0.15) / 0.7))
    q = q * q * (3 - 2 * q)
    return int(round(1 - (width - (W - 2)) * q))


def _ease(p):
    p = min(1.0, max(0.0, p))
    return 1 - (1 - p) ** 3


def _place(m, tm, x, y, keep=None):
    if keep is not None:
        cut = np.zeros_like(m)
        _stamp(cut, tm, x, y)
        m |= cut & keep
    else:
        _stamp(m, tm, x, y)


def _flap_text(s, settle_p, seed):
    """The string as it looks mid-flutter: letters settle left to right as settle_p goes 0 -> 1."""
    out = []
    n = max(1, len(s))
    for i, ch in enumerate(s):
        if ch == " " or settle_p * (n + 4) > i + 4 * hash01(i, seed):
            out.append(ch)
        else:
            out.append(_ALPHA[int(hash01(i + seed, settle_p * 40) * len(_ALPHA))])
    return "".join(out)


def _draw(style, phase, p, title, artist, hold_p):
    """phase "in" / "hold" / "out", p 0..1 within it."""
    m = np.zeros((H, W), bool)
    lines = [(title, 0), (artist, 8)]
    masks = [text_mask(s) for s, _ in lines]
    xs = [_line_x(tm.shape[1], hold_p) for tm in masks]
    if phase == "hold":
        for tm, (s, y), x in zip(masks, lines, xs):
            _place(m, tm, x, y)
        return m
    k = _ease(p) if phase == "in" else 1 - _ease(1 - p)   # 0 -> 1 coming in; 0 -> 1 going out
    if style == "slide":
        for i, (tm, (s, y), x) in enumerate(zip(masks, lines, xs)):
            side = -1 if i == 0 else 1
            if phase == "in":
                xx = x + side * (W + 4) * (1 - k)
            else:
                xx = x - side * (W + 4) * k
            _place(m, tm, int(round(xx)), y)
    elif style == "drop":
        for i, (tm, (s, y), x) in enumerate(zip(masks, lines, xs)):
            if phase == "in":
                q = min(1.0, max(0.0, p * 1.25 - i * 0.2))
                yy = y - 18 * (1 - q) ** 2 if q < 0.75 else y - 2.5 * abs(math.sin((q - 0.75) * 12)) * (1 - q) * 4
            else:
                q = min(1.0, max(0.0, p * 1.25 - (1 - i) * 0.2))
                yy = y + 18 * q * q
            _place(m, tm, x, int(round(yy)))
    elif style == "curtain":
        open_w = (W / 2 + 1) * (k if phase == "in" else 1 - k)
        keep = np.zeros((H, W), bool)
        a, b = int(W / 2 - open_w), int(math.ceil(W / 2 + open_w))
        keep[:, max(0, a):min(W, b)] = True
        for tm, (s, y), x in zip(masks, lines, xs):
            _place(m, tm, x, y, keep)
        for e in (a - 1, b):
            if 0 <= e < W:
                m[:, e] = True
    elif style == "type":
        if phase == "in":
            n = int(p * (len(title) + len(artist) + 1))
            counts = (min(n, len(title)), max(0, n - len(title)))
            typing = 0 if n <= len(title) else 1
            for i, ((s, y), x, cnt) in enumerate(zip(lines, xs, counts)):
                part = s[:cnt]
                if part:
                    _place(m, text_mask(part), x, y)
                if i == typing and int(p * 12) % 2 == 0:
                    cx = x + (text_mask(part).shape[1] + 1 if part else 0)
                    if 0 <= cx < W:
                        m[y:y + 7, cx] = True
        else:
            for tm, (s, y), x in zip(masks, lines, xs):
                _place(m, tm, x, int(round(y - 18 * k * k)))
    elif style == "flap":
        settle = k if phase == "in" else 1 - k
        for i, ((s, y), x) in enumerate(zip(lines, xs)):
            shown = _flap_text(s, settle, 11 + i) if settle < 1 else s
            if phase == "out" and settle <= 0.02:
                continue
            _place(m, text_mask(shown), x, y)
            # the hinge line of the flaps
            if settle < 1:
                tm = text_mask(shown)
                for cx in range(x, x + tm.shape[1], 6):
                    if 0 <= cx < W and int(settle * 30 + cx) % 2:
                        m[y + 3, cx:cx + 5] = False
    elif style == "zoom":
        sc = max(0.05, k if phase == "in" else 1 - k)
        for tm, (s, y), x in zip(masks, lines, xs):
            th = max(1, int(round(7 * sc)))
            rows = np.clip((np.arange(th) / sc).astype(int), 0, 6)
            squash = tm[rows]
            yy = y + (7 - th) // 2
            _place(m, squash, x, yy)
        if phase == "in" and p < 0.25:
            m[7:9, :] = True                 # the thin bar it grows out of
    return m


def frame(now, title, artist, started_at, duration, song_key):
    """The card for panels 1+2 now (16x64 mask), or None when no card is up."""
    if not started_at or not (title or artist):
        return None
    pos = now - started_at
    title = (title or "").strip()
    artist = (artist or "").strip()
    widths = [text_mask(title).shape[1], text_mask(artist).shape[1]]
    hold = _hold(widths)
    for i, at in enumerate(_times(duration)):
        u = pos - at
        if 0 <= u < IN_S + hold + OUT_S:
            key = (song_key, i)
            style = _cards.get(key)
            if style is None:
                if len(_cards) > 200:
                    _cards.clear()
                style = _cards[key] = STYLES[_style_turn[0] % len(STYLES)]
                _style_turn[0] += 1
            if u < IN_S:
                return _draw(style, "in", u / IN_S, title, artist, 0.0)
            if u < IN_S + hold:
                return _draw(style, "hold", 0.0, title, artist, (u - IN_S) / hold)
            return _draw(style, "out", (u - IN_S - hold) / OUT_S, title, artist, 1.0)
    return None
