"""tools/build_decade_shows.py [--write]

Rebuilds the saved show list (2026-11-29, operator: "clear the entire show list and redo it ... enough
shows to most likely play the entire library", names like "60s rock 4" / "50s show 2").

Run on a show machine with the app STOPPED (it writes shows.json through drivers/show_library.py, so
the deletes become sync tombstones and the web Show Designer / the other machines follow).

  * Songs are grouped by decade (2020s go with the 2010s) and genre family: hits (Oldies/Classic),
    rock, soul (R&B/Soul), rap (Hip-Hop/Rap), pop (Adult Top 40 + Dance/Electronic). A family with
    fewer than MIN_FAMILY songs goes into the decade's "mix" pool; a thin decade (50s, 10s) is one
    family, "show".
  * Each family is split into round(n / OWN_TARGET) shows of its OWN songs (about what a show plays, so
    every song in the library gets played). Every show then gets spares at the END up to what its
    rounds use (drivers/show_estimate.py's walk through the playlist) + SPARE: the least used songs of
    the same decade (then the next decade) -- they only play if the show runs long.
  * Order: songs with trivia questions first (round 1 is trivia), songs without questions in the middle
    ("Wait, how much?" plays them under its price questions), never the same artist twice in a row,
    slow songs spread out, a lively opener.
  * Rounds (the standard set): trivia (the decade, opens with a wheel spin), Fastest Finger, "Wait, how
    much?", trivia, Cliffhanger. Settings: 1000 points, 5 minute intermissions.
Without --write it only prints the plan.
"""
import collections
import json
import math
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
os.environ.setdefault("FACTOID_AI_ENABLED", "0")

OWN_TARGET = 26  # a show's OWN songs, roughly: about what its rounds play, so every song gets played
MIN_FAMILY = 24
SPARE = 6        # self tests: a 5-round show plays ~22-27 playlist songs (Fastest Finger's clips aside)
FAMILY = {"Oldies/Classic": "hits", "Rock": "rock", "R&B/Soul": "soul", "Hip-Hop/Rap": "rap",
          "Adult Top 40": "pop", "Dance/Electronic": "pop"}
PREFIX = {"1950s": "50s", "1960s": "60s", "1970s": "70s", "1980s": "80s", "1990s": "90s",
          "2000s": "00s", "2010s": "10s"}
THIN = {"1950s", "2010s"}           # one family, "show"
NEXT = {"1950s": "1960s", "1960s": "1970s", "1970s": "1980s", "1980s": "1990s", "1990s": "2000s",
        "2000s": "2010s", "2010s": "2000s"}
ROUND_TITLE = {"hits": "Hits", "rock": "Rock", "soul": "Soul", "rap": "Rap", "pop": "Pop", "mix": "Mix"}
SETTINGS = {"win_score": 1000, "intermission_minutes": 5, "exclude_explicit": False,
            "exclude_slow_dance": False, "exclude_never_charted": False, "allowed_genres": []}


def load_songs():
    from drivers.music_library import music_library, sanitize_track_key
    from drivers.music_metadata_engine import get_metadata_for
    cache = json.load(open(os.path.join(ROOT, "track_cache.json"), encoding="utf-8"))
    songs = []
    for t in music_library.all_tracks():
        key = sanitize_track_key(t["title"], t["artist"])
        m = get_metadata_for(key) or {}
        dec = m.get("decade") or ""
        if dec == "2020s":
            dec = "2010s"
        if dec not in PREFIX:
            print(f"  skipped (no decade): {t['artist']} - {t['title']}")
            continue
        try:
            energy = int(m.get("energy_rank") or 3)
        except (TypeError, ValueError):
            energy = 3
        songs.append({"file": os.path.basename(t["path"]), "title": t["title"], "artist": t["artist"],
                      "decade": dec, "genre": m.get("genre") or "", "energy": energy,
                      "slow": str(m.get("slow_dance")).lower() == "true", "q": bool(cache.get(key)),
                      "uses": 0})
    return songs


def plan_families(songs):
    """[(decade, family, [songs])] -- one entry per show, before padding."""
    out = []
    by_dec = collections.defaultdict(list)
    for s in songs:
        by_dec[s["decade"]].append(s)
    for dec in PREFIX:
        group = by_dec.get(dec, [])
        if not group:
            continue
        leftovers = []
        if dec in THIN:
            fams = {"show": group}
        else:
            fams = collections.defaultdict(list)
            for s in group:
                fams[FAMILY.get(s["genre"], "mix")].append(s)
            pool = []
            for f in [f for f in fams if f != "mix" and len(fams[f]) < MIN_FAMILY]:
                pool += fams.pop(f)
            fams["mix"] = fams.get("mix", []) + pool
            if len(fams["mix"]) < MIN_FAMILY:
                leftovers = fams.pop("mix")    # too few for a show of their own: shared out below
        else_leftovers = leftovers
        mine = []
        for fam, members in fams.items():
            n = max(1, round(len(members) / OWN_TARGET))   # nearest: no half-borrowed shows
            rnd = random.Random(f"{dec}-{fam}")
            members = members[:]
            rnd.shuffle(members)
            for i in range(n):
                mine.append((dec, fam, members[i::n]))
        # the decade's small-genre leftovers join its shows, the smallest show first
        for s in else_leftovers:
            min(mine, key=lambda e: len(e[2]))[2].append(s)
        out += mine
    return out, by_dec


def rounds_for(dec, fam):
    title = f"The {dec}!" if fam == "show" else f"{PREFIX[dec]} {ROUND_TITLE[fam]}!"
    blank = {"goal": 0, "songs": 0, "wheel": False, "decade": ""}
    return [dict(blank, type="trivia", name=title, wheel=True, decade=dec),
            dict(blank, type="fastest_finger", name=""),
            dict(blank, type="wait_how_much", name=""),
            dict(blank, type="trivia", name=""),
            dict(blank, type="cliffhanger", name="")]


def songs_used(show):
    """How many playlist songs the show's rounds use (show_estimate.minutes' walk, counted)."""
    from drivers import show_estimate, show_library
    import config
    E = show_library.preview_estimates()
    tracks = show_estimate._track_index()
    lens = [show_estimate._song_seconds(it, tracks) for it in show["items"]]
    p = 0
    carry = 0.0
    rounds = show["rounds"]

    def take():
        nonlocal p
        p += 1
        return lens[p - 1] if p - 1 < len(lens) else 230.0
    for ri, r in enumerate(rounds):
        kind = r["type"]
        if kind == "trivia":
            for _ in range(math.ceil(SETTINGS["win_score"] / max(1, E["trivia_pps"]))):
                take()
            carry = 0.0
        elif kind == "wait_how_much":
            budget = E["whm_s"] * config.ROUND_PRICE_QUESTIONS_DEFAULT / 10.0 - carry
            while budget > 0:
                budget -= take()
            carry = max(0.0, -budget)
        elif kind == "cliffhanger":
            for _ in range(1 + int(E.get("cliff_songs") or 5)):
                take()
            carry = 0.0
        else:
            carry = 0.0
        if ri == len(rounds) - 1:
            break
        opens = rounds[ri + 1]["type"] in ("wait_how_much", "fastest_finger")
        left = SETTINGS["intermission_minutes"] * 60 - carry
        carry = 0.0
        while left > E["early_end_s"]:
            L = take()
            if opens and L > left:
                carry = L - left
                break
            left -= L
    return p


def order(songs, seed):
    rnd = random.Random(seed)
    withq = [s for s in songs if s["q"]]
    noq = [s for s in songs if not s["q"]]
    rnd.shuffle(withq)
    rnd.shuffle(noq)
    # a lively opener
    for i, s in enumerate(withq):
        if s["energy"] >= 4 and not s["slow"]:
            withq.insert(0, withq.pop(i))
            break
    head, tail = withq[:12], withq[12:]
    seq = head + noq + tail            # no-question songs after round 1's trivia
    # never the same artist (or two slow songs) back to back
    for _ in range(3):
        for i in range(1, len(seq)):
            a, b = seq[i - 1], seq[i]
            if a["artist"].lower() == b["artist"].lower() or (a["slow"] and b["slow"]):
                for j in range(i + 1, len(seq)):
                    c = seq[j]
                    if c["artist"].lower() != a["artist"].lower() and not (a["slow"] and c["slow"]) \
                            and c["q"] == b["q"]:
                        seq[i], seq[j] = seq[j], seq[i]
                        break
    return seq


def build():
    songs = load_songs()
    plan, by_dec = plan_families(songs)
    for _dec, _fam, members in plan:
        for s in members:
            s["uses"] += 1
    shows, counts = [], collections.Counter()
    for dec, fam, members in plan:
        counts[(dec, fam)] += 1
        name = f"{PREFIX[dec]} {fam} {counts[(dec, fam)]}"
        show = {"name": name, "rounds": rounds_for(dec, fam), "items": []}
        chosen = list(members)
        pad_from = [dec, NEXT[dec]]
        while True:
            show["items"] = [{"type": "song", "file": s["file"], "title": s["title"], "artist": s["artist"],
                              "ending": "full"} for s in chosen]
            need = songs_used(show) + SPARE
            if len(chosen) >= need:
                break
            have = {s["file"] for s in chosen}
            cands = [s for d in pad_from for s in by_dec.get(d, []) if s["file"] not in have]
            same = [s for s in cands if s["decade"] == dec] or cands
            if not same:
                break
            # least used first, songs with questions first, then a stable shuffle
            rnd = random.Random(name + str(len(chosen)))
            pick = min(same, key=lambda s: (s["uses"], not s["q"], rnd.random()))
            pick["uses"] += 1
            chosen.append(pick)
        # its own songs first, the borrowed spares at the end (they only play if the show runs long)
        own = {s["file"] for s in members}
        seq = order(members, name) + order([s for s in chosen if s["file"] not in own], name + "+")
        show["items"] = [{"type": "song", "file": s["file"], "title": s["title"], "artist": s["artist"],
                          "ending": "full"} for s in seq]
        show["need"] = songs_used(show)
        show["decade"] = dec
        show["padded"] = len(chosen) - len(members)
        show["noq"] = sum(1 for s in seq if not s["q"])
        shows.append(show)
    return songs, shows


def main():
    write = "--write" in sys.argv
    songs, shows = build()
    from drivers import show_estimate
    print(f"{len(songs)} songs -> {len(shows)} shows")
    for s in shows:
        est = show_estimate.compute(dict(s, intro=True, outro=True, settings=SETTINGS))["by_linger"]
        print(f"  {s['name']:<10}  {len(s['items']):>3} songs (uses ~{s['need']}, {s['padded']} padding, "
              f"{s['noq']} without questions)  {est['0']:.0f}-{est['100']:.0f} min")
    played = collections.Counter(it["file"] for s in shows for it in s["items"])
    missing = [x["file"] for x in songs if x["file"] not in played]
    print(f"every song in a show: {not missing} ({len(missing)} missing); "
          f"in two or more shows: {sum(1 for v in played.values() if v > 1)}")
    if not write:
        print("(dry run -- add --write, with the app stopped, to replace the show list)")
        return
    from drivers import show_library
    import shutil
    import time
    bak = os.path.join(ROOT, f"shows.before-rebuild-{time.strftime('%Y%m%d-%H%M')}.json")
    shutil.copy2(os.path.join(ROOT, "shows.json"), bak)
    print(f"backup: {bak}")
    for old in show_library.all_shows("created"):
        show_library.delete(old["name"])
    for s in shows:
        made = show_library.create(intro=True, questions=True)
        err = show_library.rename(made["name"], s["name"])
        if err:
            raise SystemExit(f"rename to {s['name']!r} failed: {err}")
        show_library.update(s["name"], {"intro": True, "outro": True, "questions": True, "listen": True,
                                        "items": s["items"], "rounds": s["rounds"], "settings": SETTINGS})
    print(f"wrote {len(shows)} shows.")


if __name__ == "__main__":
    main()
