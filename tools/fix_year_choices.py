"""One-time revision (2026-12-04): every year question's wrong years moved into the right answer's decade
(drivers/year_choices.py). Run with the app STOPPED -- it rewrites track_cache.json, which the running
app would save over. Backs the file up first; the next sync carries the edits to the online master copy.

    python tools/fix_year_choices.py          # dry run: counts + a few examples
    python tools/fix_year_choices.py --write
"""
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
from drivers import year_choices  # noqa: E402

WHO = "Claude Code (Opus 5.5)"


def main():
    write = "--write" in sys.argv
    path = config.TRACK_CACHE_PATH
    with open(path, encoding="utf-8") as f:
        cache = json.load(f)
    years = changed = 0
    for key, lst in cache.items():
        if not isinstance(lst, list):
            continue
        for i, q in enumerate(lst):
            if not isinstance(q, dict) or not year_choices.is_year_question(q):
                continue
            years += 1
            new = year_choices.fixed(q)
            if new is q:
                continue
            changed += 1
            if changed <= 5:
                print(f"  {q.get('question')}: {q['choices']} -> {new['choices']}")
            if isinstance(new.get("audit"), dict):
                a = new["audit"] = dict(new["audit"])
                a["history"] = list(a.get("history") or []) + [{
                    "ts": time.time(), "who": WHO, "action": "edited",
                    "note": "wrong years moved into the answer's decade"}]
                del a["history"][:-30]
            lst[i] = new
    print(f"{years} year questions, {changed} revised.")
    if not write:
        print("Dry run -- add --write to save.")
        return
    backup = f"{path}.before-year-fix-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(path, backup)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    os.replace(tmp, path)
    print(f"Saved. Backup: {backup}")


if __name__ == "__main__":
    main()
