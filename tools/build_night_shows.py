"""tools/build_night_shows.py [--write]

Rebuilds the saved show list AND the saved nights (2026-12-12, operator: "shuffle the content better
... shows changing rounds within a 30 year range of a central anchor, assembly of three show nights").
Replaces tools/build_decade_shows.py's one-decade-per-show list.

Run on a show machine with the app STOPPED (shows.json through drivers/show_library.py, so deletes
become sync tombstones; nights.json through drivers/night_library.py). Without --write it only prints.

  * A night has an anchor decade and covers it +/- one decade (a 70s night: 60s, 70s, 80s). Three shows
    per night; every show visits all three decades, the wheel landing on each in turn, the opening
    decade rotating (A: mid lo hi, B: hi lo mid, C: mid hi lo). 2026-12-17: the night's first show (A)
    opens on the anchor decade -- it used to open on the decade below.
  * Rounds: A = trivia, Fastest Finger, trivia, "Wait, how much?", Cliffhanger (the night's first game
    ends on it); B = trivia, "Wait, how much?", trivia, Fastest Finger, trivia; C = trivia, Fastest
    Finger, trivia, Tipsy Simon (once a night, near the end), trivia. Game rounds stay in the decade the
    wheel just landed on; Cliffhanger declares the third decade.
  * Playlist: decade blocks (round songs + intermissions, the app's own estimate), then a few spares per
    decade at the end. No song is in two shows' main lists while unused songs of that decade remain; a
    night never repeats a song.
  * One 70s show ends its second intermission on Pink Floyd "On the Run" (round 2 `break_song`).
"""
import collections
import math
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
os.chdir(ROOT)
os.environ.setdefault("FACTOID_AI_ENABLED", "0")

import build_decade_shows as B   # noqa: E402  (load_songs, order, SETTINGS)

ANCHORS = [("1960s", 1), ("1970s", 3), ("1980s", 3), ("1990s", 2), ("2000s", 1)]
ORDER = ["1950s", "1960s", "1970s", "1980s", "1990s", "2000s", "2010s"]
SHORT = B.PREFIX
SPARE_PER_DECADE = 2
STORY_FILE = "Pink Floyd - On The Run (2023 Remaster).mp3"
STORY_NIGHT = ("1970s", 1, "A")       # its round 2 is the 70s
SIMON_SONGS = 2                        # a Tipsy Simon round plays a song or two under the game
LAYOUT = {   # (type, which decade 0/1/2, wheel)
    "A": [("trivia", 0, True), ("fastest_finger", 0, False), ("trivia", 1, True),
          ("wait_how_much", 1, False), ("cliffhanger", 2, False)],
    "B": [("trivia", 0, True), ("wait_how_much", 0, False), ("trivia", 1, True),
          ("fastest_finger", 1, False), ("trivia", 2, True)],
    "C": [("trivia", 0, True), ("fastest_finger", 0, False), ("trivia", 1, True),
          ("simon", 1, False), ("trivia", 2, True)],
}
ROTATE = {"A": (1, 0, 2), "B": (2, 0, 1), "C": (1, 2, 0)}
ROUND_NAME = {"trivia": "", "fastest_finger": "", "wait_how_much": "", "cliffhanger": "Cliffhanger",
              "simon": "Tipsy Simon"}


def per_round_use(rounds):
    """Playlist songs each round uses, its following intermission included (the walk in
    build_decade_shows.songs_used, split per round)."""
    from drivers import show_library
    import config
    E = show_library.preview_estimates()
    L = 230.0
    out = []
    carry = 0.0
    for ri, r in enumerate(rounds):
        n = 0.0
        kind = r["type"]
        if kind == "trivia":
            n += math.ceil(B.SETTINGS["win_score"] / max(1, E["trivia_pps"]))
            carry = 0.0
        elif kind == "wait_how_much":
            budget = E["whm_s"] * config.ROUND_PRICE_QUESTIONS_DEFAULT / 10.0 - carry
            while budget > 0:
                budget -= L
                n += 1
            carry = max(0.0, -budget)
        elif kind == "cliffhanger":
            n += 1 + int(E.get("cliff_songs") or 5)
            carry = 0.0
        elif kind == "simon":
            n += SIMON_SONGS
            carry = 0.0
        else:
            carry = 0.0
        if ri < len(rounds) - 1:
            left = B.SETTINGS["intermission_minutes"] * 60 - carry
            carry = 0.0
            while left > E["early_end_s"]:
                n += 1
                left -= L
        out.append(int(math.ceil(n)))
    return out


def build(seed="nights-20261212"):
    songs = B.load_songs()
    by_dec = collections.defaultdict(list)
    for s in songs:
        if s["file"] == STORY_FILE:
            continue
        by_dec[s["decade"]].append(s)
    rnd = random.Random(seed)
    for d in by_dec:
        rnd.shuffle(by_dec[d])
    nights, shows = [], []
    for anchor, count in ANCHORS:
        i = ORDER.index(anchor)
        decs = ORDER[i - 1:i + 2]
        for k in range(1, count + 1):
            night_used = set()
            names = []
            for letter in "ABC":
                order3 = [decs[j] for j in ROTATE[letter]]
                rounds = []
                for rtype, which, wheel in LAYOUT[letter]:
                    dec = order3[which]
                    name = ""
                    if rtype == "trivia" and wheel:
                        name = f"The {SHORT[dec]}!"
                    rounds.append({"type": rtype, "name": name or ROUND_NAME.get(rtype, ""), "goal": 0,
                                   "songs": 8 if rtype == "fastest_finger" else 0,
                                   "wheel": wheel, "decade": dec})
                use = per_round_use(rounds)
                need = collections.OrderedDict()
                for r, n in zip(rounds, use):
                    need[r["decade"]] = need.get(r["decade"], 0) + n
                story = (anchor, k, letter) == STORY_NIGHT
                if story:
                    rounds[1]["break_song"] = STORY_FILE
                blocks, spares = [], []
                for dec, n in need.items():
                    got = take(by_dec[dec], n, night_used)
                    blocks.append((dec, got))
                for dec in need:
                    spares += take(by_dec[dec], SPARE_PER_DECADE, night_used, spare=True)
                name = f"{SHORT[anchor]} {k}{letter}"
                seq = []
                for dec, got in blocks:
                    seq += B.order(got, f"{name}-{dec}")
                seq += B.order(spares, name + "+")
                items = [{"type": "song", "file": s["file"], "title": s["title"], "artist": s["artist"],
                          "ending": "full"} for s in seq]
                shows.append({"name": name, "rounds": rounds, "items": items, "need": sum(use),
                              "blocks": [(d, len(g)) for d, g in blocks], "story": story})
                names.append(name)
            for sh in shows[-3:]:
                sh["night"] = night_used
            lo, hi = SHORT[decs[0]], SHORT[decs[-1]]
            nights.append({"name": f"{SHORT[anchor]} Night {k} ({lo}-{hi})", "shows": names})
    # every song somewhere: the songs no show got become extra spares (at the very end) of the
    # thinnest show covering their decade, never twice in a night
    for s in [x for d in by_dec for x in by_dec[d] if x["uses"] == 0]:
        homes = [sh for sh in shows if s["decade"] in {r["decade"] for r in sh["rounds"]}
                 and s["file"] not in sh["night"]]
        if not homes:
            continue
        sh = min(homes, key=lambda h: len(h["items"]))
        sh["items"].append({"type": "song", "file": s["file"], "title": s["title"], "artist": s["artist"],
                            "ending": "full"})
        sh["night"].add(s["file"])
        s["uses"] += 1
    return songs, shows, nights


def take(pool, n, night_used, spare=False):
    """n songs of a decade: never used yet first (main lists), then the least used; never twice a night."""
    got = []
    for _ in range(n):
        cands = [s for s in pool if s["file"] not in night_used]
        if not cands:
            break
        if spare:
            pick = min(cands, key=lambda s: (s["uses"], not s["q"]))
        else:
            fresh = [s for s in cands if s["uses"] == 0]
            pick = fresh[0] if fresh else min(cands, key=lambda s: (s["uses"], not s["q"]))
        pick["uses"] += 1
        night_used.add(pick["file"])
        got.append(pick)
    return got


def main():
    write = "--write" in sys.argv
    songs, shows, nights = build()
    from drivers import show_estimate
    print(f"{len(songs)} songs -> {len(shows)} shows, {len(nights)} nights")
    for nt in nights:
        print(f"\n{nt['name']}")
        for s in [x for x in shows if x["name"] in nt["shows"]]:
            est = show_estimate.compute(dict(s, intro=True, outro=True, settings=B.SETTINGS))["by_linger"]
            rr = " / ".join(f"{r['type'].replace('_', ' ')} {SHORT.get(r['decade'], '')}" for r in s["rounds"])
            blocks = ", ".join(f"{SHORT[d]} {n}" for d, n in s["blocks"])
            print(f"  {s['name']:<7} {len(s['items']):>3} songs (uses ~{s['need']}; {blocks})  "
                  f"{est['0']:.0f}-{est['100']:.0f} min{'  [On the Run ends break 3]' if s['story'] else ''}")
            print(f"          {rr}")
    played = collections.Counter(it["file"] for s in shows for it in s["items"])
    missing = [x for x in songs if x["file"] not in played and x["file"] != STORY_FILE]
    multi = sum(1 for v in played.values() if v > 1)
    print(f"\nsongs in no show: {len(missing)} "
          f"({dict(collections.Counter(x['decade'] for x in missing))}); in two or more shows: {multi}")
    if not write:
        print("(dry run -- add --write, with the app stopped, to replace the shows and nights)")
        return
    from drivers import show_library, night_library
    import shutil
    import time
    stamp = time.strftime('%Y%m%d-%H%M')
    for f in ("shows.json", "nights.json"):
        if os.path.exists(os.path.join(ROOT, f)):
            shutil.copy2(os.path.join(ROOT, f), os.path.join(ROOT, f"{f[:-5]}.before-nights-{stamp}.json"))
    print(f"backups: shows/nights.before-nights-{stamp}.json")
    for old in show_library.all_shows("created"):
        show_library.delete(old["name"])
    for s in shows:
        made = show_library.create(intro=True, questions=True)
        err = show_library.rename(made["name"], s["name"])
        if err:
            raise SystemExit(f"rename to {s['name']!r} failed: {err}")
        show_library.update(s["name"], {"intro": True, "outro": True, "questions": True, "listen": True,
                                        "items": s["items"], "rounds": s["rounds"], "settings": B.SETTINGS})
    for n in night_library.all_nights()["nights"]:
        night_library.delete(n["name"])
    for n in nights:
        night_library.save(n["name"], n["shows"])
    night_library.mark_loaded(nights[0]["name"])
    print(f"wrote {len(shows)} shows and {len(nights)} nights; auto-start night: {nights[0]['name']}.")


if __name__ == "__main__":
    main()
