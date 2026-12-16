"""tools/build_country_night.py [--write]

Adds ONE saved night, "Country Night", of three shows "Country A/B/C" (2026-12-16, after Add Tracks 4
brought in 154 country songs). Country songs only (music_metadata genre "Country"), shows limited to the
Country genre. Same round layout and wheel rotation as tools/build_night_shows.py; every show visits the two
biggest country decades plus an old-school decade (the older decade with the most songs left). Country songs from other decades go in as spares
of the show whose nearest decade they are next to (they only play if a show runs long).

Leaves every other show and night alone; re-running replaces only the Country shows and night. Saving the
night also makes it the auto-start night (night_library.save marks it last-loaded). Run on a show machine with the app STOPPED; without --write it only prints.
"""
import collections
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
os.chdir(ROOT)
os.environ.setdefault("FACTOID_AI_ENABLED", "0")

import build_night_shows as N   # noqa: E402
B = N.B
NIGHT = "Country Night"
PREFIX = "Country"


def build(seed="country-20261216"):
    songs = [s for s in B.load_songs() if s["genre"].strip().lower() == "country" and s["file"] != N.STORY_FILE]
    by_dec = collections.defaultdict(list)
    for s in songs:
        by_dec[s["decade"]].append(s)
    rnd = random.Random(seed)
    for d in by_dec:
        rnd.shuffle(by_dec[d])
    # the two biggest country decades carry every show; the third ("old-school") slot is whichever of
    # the older decades still has the most unused songs, so a thin decade isn't asked for three shows
    top = sorted(by_dec, key=lambda d: -len(by_dec[d]))
    main2 = sorted(top[:2], key=N.ORDER.index)
    olds = [d for d in N.ORDER if d < main2[0] and by_dec.get(d)]
    night_used, shows = set(), []
    for letter in "ABC":
        old = max(olds, key=lambda d: (sum(s["file"] not in night_used for s in by_dec[d]), d))
        decs = [old] + main2
        order3 = [decs[j] for j in N.ROTATE[letter]]
        rounds = []
        for rtype, which, wheel in N.LAYOUT[letter]:
            dec = order3[which]
            name = f"{N.SHORT[dec]} Country!" if (rtype == "trivia" and wheel) else N.ROUND_NAME.get(rtype, "")
            rounds.append({"type": rtype, "name": name, "goal": 0, "songs": 8 if rtype == "fastest_finger" else 0,
                           "wheel": wheel, "decade": dec})
        use = N.per_round_use(rounds)
        need = collections.OrderedDict()
        for r, n in zip(rounds, use):
            need[r["decade"]] = need.get(r["decade"], 0) + n
        blocks, spares = [], []
        for dec, n in need.items():
            blocks.append((dec, N.take(by_dec[dec], n, night_used)))
        for dec in need:
            spares += N.take(by_dec[dec], N.SPARE_PER_DECADE, night_used, spare=True)
        name = f"{PREFIX} {letter}"
        seq = []
        for dec, got in blocks:
            seq += B.order(got, f"{name}-{dec}")
        seq += B.order(spares, name + "+")
        shows.append({"name": name, "rounds": rounds, "seq": seq, "need": sum(use),
                      "short": {d: len(g) for d, g in blocks}, "want": dict(need)})
    # unused country songs (incl. other decades) become extra spares, thinnest show first
    left = [s for s in songs if s["file"] not in night_used]
    for s in left:
        sh = min(shows, key=lambda h: len(h["seq"]))
        sh["seq"].append(s)
        night_used.add(s["file"])
    return songs, by_dec, sorted({r["decade"] for sh in shows for r in sh["rounds"]}), shows


def main():
    write = "--write" in sys.argv
    import config
    songs, by_dec, decs, shows = build()
    settings = dict(B.SETTINGS, allowed_genres=["Country"] if "Country" in config.MUSIC_GENRES else [])
    print(f"{len(songs)} country songs: " + ", ".join(f"{N.SHORT.get(d, d)} {len(v)}" for d, v in sorted(by_dec.items())))
    print(f"night decades: {', '.join(decs)}; genre filter: {settings['allowed_genres'] or 'none'}")
    from drivers import show_estimate
    items_of = lambda sh: [{"type": "song", "file": s["file"], "title": s["title"], "artist": s["artist"],
                            "ending": "full"} for s in sh["seq"]]
    for sh in shows:
        est = show_estimate.compute({"rounds": sh["rounds"], "items": items_of(sh), "intro": True, "outro": True,
                                     "settings": settings})["by_linger"]
        rr = " / ".join(f"{r['type'].replace('_', ' ')} {N.SHORT[r['decade']]}" for r in sh["rounds"])
        short = [f"{N.SHORT[d]} got {sh['short'][d]} of {sh['want'][d]}" for d in sh["want"] if sh["short"][d] < sh["want"][d]]
        noq = sum(1 for s in sh["seq"] if not s["q"])
        print(f"  {sh['name']}: {len(sh['seq'])} songs (uses ~{sh['need']}), {est['0']:.0f}-{est['100']:.0f} min, "
              f"{noq} without questions{'; SHORT: ' + ', '.join(short) if short else ''}")
        print(f"      {rr}")
    if not write:
        print("(dry run -- add --write, with the app stopped)")
        return
    import shutil
    import time
    from drivers import show_library, night_library
    stamp = time.strftime("%Y%m%d-%H%M")
    for f in ("shows.json", "nights.json"):
        if os.path.exists(f):
            shutil.copy2(f, f"{f[:-5]}.before-country-{stamp}.json")
    for sh in shows:
        if show_library.get(sh["name"]):
            show_library.delete(sh["name"])
        made = show_library.create(intro=True, questions=True)
        err = show_library.rename(made["name"], sh["name"])
        if err:
            raise SystemExit(f"rename to {sh['name']!r} failed: {err}")
        show_library.update(sh["name"], {"intro": True, "outro": True, "questions": True, "listen": True,
                                         "items": items_of(sh), "rounds": sh["rounds"], "settings": settings})
    night_library.save(NIGHT, [sh["name"] for sh in shows])
    print(f"wrote {len(shows)} shows + night {NIGHT!r} (backups *.before-country-{stamp}.json)")


if __name__ == "__main__":
    main()
