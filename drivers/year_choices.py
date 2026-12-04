"""Year questions: the wrong years come from the right answer's decade (2026-12-04, operator: "those
questions are too easy if you just know the decade you are playing in" -- a 70s show asking "1975,
1983, 1962 or 1990?" gives the answer away).

  fixed(q)                 -> q with every off-decade wrong year swapped for one in the decade (a copy;
                              q itself when nothing needed changing)
  same_decade(correct, wrong) -> the generator's version: the three wrong answers, decade-matched

A year question is one whose choices are all plain four-digit years. Wrong years already inside the
decade are kept; the swaps are picked from the rest of the decade (never past this year), seeded by the
question id so every machine -- and the runtime safety net in factoid_engine -- picks the same ones.
"""
import datetime
import random
import re

_YEAR = re.compile(r"^\s*(19\d\d|20\d\d)\s*$")


def _year(x):
    m = _YEAR.match(str(x))
    return int(m.group(1)) if m else None


def _pool(correct, taken):
    top = min(correct // 10 * 10 + 9, max(correct, datetime.date.today().year))
    return [y for y in range(correct // 10 * 10, top + 1) if y not in taken]


def is_year_question(q):
    ch = q.get("choices") or []
    ci = q.get("correct_index", -1)
    return len(ch) >= 2 and 0 <= ci < len(ch) and all(_year(c) is not None for c in ch)


def fixed(q):
    if not is_year_question(q):
        return q
    ch = [_year(c) for c in q["choices"]]
    correct = ch[q["correct_index"]]
    dec = correct // 10
    bad = [i for i, y in enumerate(ch) if i != q["correct_index"] and y // 10 != dec]
    if not bad:
        return q
    rng = random.Random(f"{q.get('qid') or q.get('question')}|{correct}")
    pool = _pool(correct, set(ch))
    rng.shuffle(pool)
    if len(pool) < len(bad):
        return q                     # (can't happen with ten years a decade -- leave it be)
    swap = {}
    for i in bad:
        new = pool.pop()
        swap[str(ch[i])] = str(new)
        ch[i] = new
    out = dict(q)
    out["choices"] = [str(y) for y in ch]
    long = q.get("choices_long")
    if isinstance(long, list) and len(long) == len(ch):
        nl = []
        for i, txt in enumerate(long):
            t = str(txt)
            if i in bad:
                old = str(_year(q["choices"][i]))
                t = t.replace(old, str(ch[i])) if old in t else str(ch[i])
            nl.append(t)
        out["choices_long"] = nl
    return out


def same_decade(correct, wrong):
    """New questions (factoid_engine's AI parse): `wrong` decade-matched when this is a year question."""
    c = _year(correct)
    if c is None or not all(_year(w) is not None for w in wrong):
        return wrong
    q = fixed({"choices": [correct] + list(wrong), "correct_index": 0, "question": f"{correct}|{'|'.join(wrong)}"})
    return q["choices"][1:]
