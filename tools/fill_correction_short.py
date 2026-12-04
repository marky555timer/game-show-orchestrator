"""False True/False questions: the truth in one or two words for the LED reveal (2026-12-04).

  python tools/fill_correction_short.py ask [--cache FILE]
                                                # AI (config.QUESTION_AUDIT_MODEL) writes them into
                                                # correction_short_results.json -- the app can be running;
                                                # --cache reads another machine's track_cache.json copy
                                                # (the AI key lives on the PC)
  python tools/fill_correction_short.py apply   # app STOPPED: puts them in track_cache.json (backed up
                                                # first); the next sync carries them to the online copy

A question the AI can't honestly sum up in one or two words gets correction_short "" (checked, nothing
to show), so it isn't asked again.
"""
import json
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import config  # noqa: E402

RESULTS = os.path.join(ROOT, "correction_short_results.json")
WHO = "Claude Code (Opus 5.5)"


def _false_tf(cache):
    for key, lst in cache.items():
        if not isinstance(lst, list):
            continue
        for q in lst:
            if (isinstance(q, dict) and q.get("qid") and q.get("choices") == ["True", "False"]
                    and q.get("correct_index") == 1):
                yield key, q


def _prompt(key, q):
    return (
        "A live music-trivia show asked this True/False statement, and the answer is FALSE.\n"
        f"Song: {key}\n"
        f"Statement: {q.get('question_long') or q.get('question')}\n"
        f"What's really true (from the show's notes): {q.get('correction') or '(none given)'}\n"
        f"Background: {q.get('full') or ''}\n\n"
        "At the reveal, the LED board can show what's actually true in ONE or TWO words, big "
        "(a name, a year, a place, a number -- e.g. \"Prince\", \"1975\", \"Detroit\", \"Two writers\"). "
        "Give those words ONLY if the truth honestly fits in one or two words AND you are sure it is "
        "accurate; otherwise give an empty string. Never guess.\n"
        "Reply with ONLY a single-line JSON object: {\"short\": \"...\"}"
    )


def ask():
    from drivers import factoid_engine, question_audit
    src = sys.argv[sys.argv.index("--cache") + 1] if "--cache" in sys.argv else config.TRACK_CACHE_PATH
    with open(src, encoding="utf-8") as f:
        cache = json.load(f)
    done = json.load(open(RESULTS, encoding="utf-8")) if os.path.exists(RESULTS) else {}
    todo = [(k, q) for k, q in _false_tf(cache) if "correction_short" not in q and q["qid"] not in done]
    print(f"{len(todo)} false True/False questions to do ({len(done)} already in {RESULTS}).")

    def one(item):
        key, q = item
        try:
            obj = question_audit._ask_json(_prompt(key, q), model=config.QUESTION_AUDIT_MODEL, max_tokens=200)
            return q["qid"], factoid_engine.clean_correction_short(obj.get("short", "")), q
        except Exception as exc:
            print(f"  {q['qid']}: {exc}")
            return q["qid"], None, q

    with ThreadPoolExecutor(max_workers=6) as pool:
        for n, (qid, short, q) in enumerate(pool.map(one, todo), 1):
            if short is None:
                continue
            done[qid] = short
            if short:
                print(f"  {short!r:22} <- {q.get('question')}")
            if n % 20 == 0:
                json.dump(done, open(RESULTS, "w", encoding="utf-8"), indent=1)
    json.dump(done, open(RESULTS, "w", encoding="utf-8"), indent=1)
    print(f"{sum(1 for v in done.values() if v)} with words, {sum(1 for v in done.values() if not v)} without.")


def apply():
    done = json.load(open(RESULTS, encoding="utf-8"))
    path = config.TRACK_CACHE_PATH
    with open(path, encoding="utf-8") as f:
        cache = json.load(f)
    n = 0
    for key, lst in cache.items():
        if not isinstance(lst, list):
            continue
        for i, q in enumerate(lst):
            if not isinstance(q, dict) or q.get("qid") not in done or "correction_short" in q:
                continue
            new = dict(q, correction_short=done[q["qid"]])
            if done[q["qid"]] and isinstance(new.get("audit"), dict):
                a = new["audit"] = dict(new["audit"])
                a["history"] = list(a.get("history") or []) + [{
                    "ts": time.time(), "who": WHO, "action": "edited",
                    "note": f"LED reveal words: {done[q['qid']]}"}]
                del a["history"][:-30]
            lst[i] = new
            n += 1
    backup = f"{path}.before-correction-short-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(path, backup)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f)
    os.replace(tmp, path)
    print(f"{n} questions updated. Backup: {backup}")


if __name__ == "__main__":
    {"ask": ask, "apply": apply}[sys.argv[1] if len(sys.argv) > 1 else "ask"]()
