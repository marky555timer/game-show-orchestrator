"""tools/fix_night_openers.py [--write]

2026-12-17 (operator: "choosing a decade night ... the first show starts with a spin into the decade
previous the selected main date theme. This should not happen"). tools/build_night_shows.py opened
every night's first show (the A show) on the decade BELOW the anchor. This fixes the saved shows in
place (hand edits kept): in each decade night's first show the opening decade and the anchor decade
swap places everywhere (round decades, "The 60s!" names), a story break_song follows its decade, and
the playlist is re-ordered so the anchor decade's songs come first.

Run on a show machine with the app STOPPED. Without --write it only prints.
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
os.environ.setdefault("FACTOID_AI_ENABLED", "0")

from drivers import show_library, night_library   # noqa: E402
from drivers.music_library import sanitize_track_key   # noqa: E402
from drivers.music_metadata_engine import get_metadata_for   # noqa: E402

NIGHT_RE = re.compile(r"^(\d0)s Night \d+ \(")


def full(short):
    n = int(short)
    return f"{1900 + n if n >= 50 else 2000 + n}s"


def short(dec):
    return dec[2:]


def item_decade(it):
    return (get_metadata_for(sanitize_track_key(it.get("title") or "", it.get("artist") or "")) or {}).get("decade") or ""


def fix(show, anchor):
    rounds = [dict(r) for r in show["rounds"]]
    opener = next((r["decade"] for r in rounds if r.get("decade")), "")
    if not opener or opener == anchor:
        return None
    swap = {opener: anchor, anchor: opener}
    story = [i for i, r in enumerate(rounds) if r.get("break_song")]
    story_dec = {i: rounds[i]["decade"] for i in story}
    for r in rounds:
        old = r.get("decade")
        if old in swap:
            r["decade"] = swap[old]
            if r.get("name") == f"The {short(old)}!":
                r["name"] = f"The {short(swap[old])}!"
    for i in story:   # the story song stays in its decade: last round of that decade before the end
        want = story_dec[i]
        if rounds[i]["decade"] != want:
            song = rounds[i].pop("break_song")
            homes = [j for j, r in enumerate(rounds[:-1]) if r.get("decade") == want]
            if homes:
                rounds[homes[-1]]["break_song"] = song
    order = []
    for r in rounds:
        if r.get("decade") and r["decade"] not in order:
            order.append(r["decade"])
    items = list(show["items"])
    rank, last = [], len(order)
    for it in items:
        d = item_decade(it) if it.get("type") == "song" else ""
        last = order.index(d) if d in order else last
        rank.append(last)
    items = [it for _, _, it in sorted(zip(rank, range(len(items)), items), key=lambda x: (x[0], x[1]))]
    return rounds, items, opener


def main():
    write = "--write" in sys.argv
    shows = {s["name"]: s for s in show_library.all_shows("created")}
    todo = []
    for nt in night_library.all_nights()["nights"]:
        m = NIGHT_RE.match(nt["name"])
        if not m or not nt["shows"]:
            print(f"skip  {nt['name']}")
            continue
        anchor = full(m.group(1))
        first = shows.get(nt["shows"][0])
        if not first:
            print(f"skip  {nt['name']}: first show {nt['shows'][0]!r} missing")
            continue
        got = fix(first, anchor)
        if not got:
            print(f"ok    {nt['name']}: {first['name']} already opens on {short(anchor)}")
            continue
        rounds, items, opener = got
        rr = " / ".join(f"{r['type'][:6]} {short(r['decade']) if r.get('decade') else '--'}"
                        f"{' +story' if r.get('break_song') else ''}" for r in rounds)
        firsts = [item_decade(it) for it in items[:3]]
        print(f"FIX   {nt['name']}: {first['name']} opened on {short(opener)} -> {short(anchor)}\n"
              f"        {rr}\n        playlist starts: {', '.join(short(d) if d else '?' for d in firsts)}")
        todo.append((first["name"], rounds, items))
    if not write:
        print("(dry run -- add --write, with the app stopped)")
        return
    import shutil
    import time
    stamp = time.strftime("%Y%m%d-%H%M")
    shutil.copy2("shows.json", f"shows.before-openers-{stamp}.json")
    for name, rounds, items in todo:
        show_library.update(name, {"rounds": rounds, "items": items})
    print(f"fixed {len(todo)} shows; backup shows.before-openers-{stamp}.json")


if __name__ == "__main__":
    main()
