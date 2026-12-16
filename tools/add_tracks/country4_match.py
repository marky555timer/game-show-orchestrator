"""Round 4: match country4_wishlist.WISH to the source files (a TSV of artist folder, base name, size,
path) and to the library already in audio/music. Writes country4_matches.json and prints a report.

    python tools/add_tracks/country4_match.py <files.tsv>
"""
import json
import os
import re
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from country4_wishlist import WISH  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BAD = re.compile(r"\b(live|remix|mix|karaoke|instrumental|acoustic|demo|edit|interview|medley|reprise|"
                 r"commentary|tribute|cover|extended|club|dance version|re-?record(ed)?|duet version)\b", re.I)


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)          # drop (feat. ...), [Live] etc. for the core title
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\b(the|a|an)\b", " ", s)
    return " ".join(s.split())


def core(title):
    t = norm(title)
    return t


def main(tsv):
    files = []
    with open(tsv, encoding="utf-8-sig") as f:
        for ln in f:
            parts = ln.rstrip("\r\n").split("\t")
            if len(parts) == 4:
                files.append({"artist": parts[0], "name": parts[1], "size": int(parts[2]), "path": parts[3]})
    lib = [norm(os.path.splitext(n)[0]) for n in os.listdir(os.path.join(ROOT, "audio", "music"))]
    picks, missing, have = [], [], []
    for artist, title, year in WISH:
        want = core(title)
        # already in the library? (title words inside a library name that also carries the artist's surname)
        surname = norm(artist).split()[-1]
        if any(want in n and surname in n for n in lib):
            have.append((artist, title))
            continue
        cands = []
        for fobj in files:
            if not re.search(re.escape(artist.lower()), fobj["artist"].lower()):
                continue
            nm = norm(re.sub(r"^\d+[\s._-]+", "", fobj["name"]))    # drop track numbers
            raw = fobj["name"] + " " + fobj["path"]
            if want and (nm == want or nm.endswith(" " + want) or nm.startswith(want + " ") or f" {want} " in f" {nm} "):
                score = 0
                score += 10 if nm == want or nm.endswith(want) else 0
                score -= 20 if BAD.search(raw.replace(title, "")) or re.search(r"double live", raw, re.I) else 0
                score -= 5 if re.search(r"greatest|hits|best of|collection|essential", fobj["path"], re.I) else 0
                score += min(fobj["size"], 15_000_000) / 3_000_000       # prefer real bitrate
                cands.append((score, fobj))
        if not cands:
            missing.append((artist, title, year))
            continue
        cands.sort(key=lambda c: -c[0])
        best = cands[0][1]
        picks.append({"artist": artist, "title": title, "year": year, "path": best["path"],
                      "size": best["size"], "flag": bool(re.search(r"double live|\[live\]|\(live\)|karaoke|remix", best["path"], re.I)),
                      "alts": len(cands) - 1})
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "country4_matches.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"picks": picks, "missing": missing, "have": have}, f, indent=1)
    print(f"{len(picks)} found, {len(missing)} not on the drive, {len(have)} already in the library")
    for p in picks:
        print(f"{'!' if p['flag'] else ' '} {p['year']} {p['artist']} - {p['title']}  <- {os.path.basename(p['path'])} ({p['size']//1000} kB)")
    print("-- not on the drive:")
    for m in missing:
        print("  ", m)
    print("-- already in the library:")
    for h in have:
        print("  ", h)


if __name__ == "__main__":
    main(sys.argv[1])
