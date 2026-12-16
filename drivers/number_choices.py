"""Number questions: the right answer lands at either end as often as in the middle (2026-12-12).

Operator audit: with four number choices the right one should be the lowest ~25% and the highest ~25% of
the time. The question writers put it in the middle almost always -- 88% of counting questions ("How
many members...?": 4, *5*, 6, 7) and 98% of "Wait, how much?" prices (one wrong price below, two
above) -- so "pick a middle one" won.

The fix keeps each question's own spacing (how far every wrong answer sits from the right one) and only
decides, at random, which SIDE each wrong answer falls on, so the right answer is equally likely to be
the lowest, either middle value, or the highest. Nothing is written back to the question data.

  balanced(q)                    -> q (a copy when changed) for plain whole-number choices ("5", "#3",
                                    "12 weeks", "1,200"); year questions are left to drivers/year_choices.py.
                                    Seeded by the question id, so every machine shows the same choices.
  spread_wrong(correct, wrong, seed) -> the same for a freshly generated question's wrong answers.
  spread_prices(correct, wrong)  -> "Wait, how much?" prices ("$1.25"): by ratio (2x above <-> half below),
                                    random per draw (drivers/price_bank_engine.py tidies them afterwards).
"""
import random
import re

_NUM = re.compile(r"^(\s*[#$]?\s*)(\d{1,3}(?:,\d{3})+|\d+)(\s*[A-Za-z%]*\.?\s*)$")


def _parse(s):
    m = _NUM.match(str(s))
    if not m:
        return None
    return m.group(1), int(m.group(2).replace(",", "")), m.group(3), "," in m.group(2)


def _fmt(prefix, v, suffix, commas):
    return f"{prefix}{v:,}{suffix}" if commas or v >= 10000 else f"{prefix}{v}{suffix}"


def _sides(n_wrong, rng, can_go_below):
    """How many wrong answers go below the right one: uniform over every position of the right answer
    (0 below = it is the lowest ... n_wrong below = it is the highest), within what fits."""
    k = rng.randint(0, n_wrong)
    return min(k, can_go_below)


def _place(c, dists, below_count, floor, rng):
    """New wrong values: `below_count` of them go below c (mirrored distance, or the nearest free value
    above the floor when the mirror doesn't fit -- "3 members" has only 1 and 2 below it), the rest
    above at their own distance; collisions are pushed further out."""
    order = list(range(len(dists)))
    rng.shuffle(order)
    below = set(order[:below_count])
    taken = {c}
    out = [None] * len(dists)
    for i in sorted(range(len(dists)), key=lambda j: dists[j]):
        if i in below:
            free = [v for v in range(max(floor, c - dists[i] - 50), c) if v not in taken]
            if free:
                v = min(free, key=lambda x: abs(x - (c - dists[i])))
                taken.add(v)
                out[i] = v
                continue
        v = c + dists[i]
        while v in taken:
            v += 1
        taken.add(v)
        out[i] = v
    return out


def spread_wrong(correct, wrong, seed=""):
    """The wrong answers of a number question, re-sided (unchanged when they aren't all plain whole
    numbers in the right answer's format)."""
    pc = _parse(correct)
    pw = [_parse(w) for w in wrong]
    if pc is None or any(p is None for p in pw) or not wrong:
        return list(wrong)
    prefix, c, suffix, commas = pc
    if any((p[0].strip(), p[2].strip().lower()) != (prefix.strip(), suffix.strip().lower()) for p in pw):
        return list(wrong)           # mixed formats ("3 weeks" vs "#3"): leave it
    if 1900 <= c <= 2099 and all(1900 <= p[1] <= 2099 for p in pw):
        return list(wrong)           # years: drivers/year_choices.py
    vals = [p[1] for p in pw]
    floor = 0 if min(vals + [c]) == 0 else 1
    dists = [max(1, abs(v - c)) for v in vals]
    rng = random.Random(f"{seed}|{correct}")
    can_below = max(0, c - floor)          # whole numbers free below the right answer
    new = _place(c, dists, _sides(len(dists), rng, can_below), floor, rng)
    return [_fmt(prefix, v, suffix, commas or pw[i][3]) for i, v in enumerate(new)]


def balanced(q):
    ch = q.get("choices") or []
    ci = q.get("correct_index", -1)
    if len(ch) < 3 or not (0 <= ci < len(ch)) or q.get("category") == "price_game":
        return q
    wrong_idx = [i for i in range(len(ch)) if i != ci]
    new = spread_wrong(ch[ci], [ch[i] for i in wrong_idx], q.get("qid") or q.get("question") or "")
    if new == [ch[i] for i in wrong_idx]:
        return q
    out = dict(q)
    choices = list(ch)
    for i, v in zip(wrong_idx, new):
        choices[i] = v
    out["choices"] = choices
    long = q.get("choices_long")
    if isinstance(long, list) and len(long) == len(ch):
        nl = list(long)
        for i, v in zip(wrong_idx, new):
            old = str(ch[i]).strip()
            t = str(long[i])
            nl[i] = t.replace(old, v.strip(), 1) if old and old in t else v
        out["choices_long"] = nl
    return out


def _money(s):
    try:
        return float(str(s).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


def spread_prices(correct, wrong, rng=random):
    """Prices by RATIO: a wrong price 1.9x the right one can become 1/1.9 of it, and so on. Returns
    the wrong prices as "$x.xx" strings (the caller tidies them), unchanged if any can't be read."""
    c = _money(correct)
    ws = [_money(w) for w in wrong]
    if c is None or c <= 0 or not ws or any(w is None or w <= 0 for w in ws):
        return list(wrong)
    ups = [max(w / c, c / w, 1.15) for w in ws]
    k = rng.randint(0, len(ups))
    order = list(range(len(ups)))
    rng.shuffle(order)
    below = set(order[:k])
    out = []
    for i, u in enumerate(ups):
        v = c / u if i in below else c * u
        out.append(f"${v:,.2f}")
    return out
