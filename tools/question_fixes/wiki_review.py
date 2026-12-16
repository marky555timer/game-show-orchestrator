"""Turn wiki_audit results into a review list, and apply the decisions.

    python wiki_review.py summary <results.jsonl>
    python wiki_review.py list <results.jsonl> <verdict> [start] [count]   # numbered items to review
    python wiki_review.py apply <results.jsonl> <decisions.json> [--write]

decisions.json: {"<qid>": "accept" | "reject" | "remove" | {field: value, ...}}
  accept  -> apply the auditor's changes as given
  {...}   -> apply these field values instead (hand-corrected)
  remove  -> delete the question (logged by the app's own sync as a tombstone)
  reject  -> leave it unchanged
Every applied change gets an audit-history entry; a backup is written first.
"""
import json, os, shutil, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
WHO = "Claude Code (Opus 5.5) + Sonnet 5.5 vs Wikipedia"
INTS = {"correct_index", "release_year"}
LISTS = {"choices", "choices_long"}


def load(path):
    return [json.loads(l) for l in open(path, encoding="utf-8")]


def flat(recs):
    for r in recs:
        if not r.get("ok"):
            continue
        for x in r["results"]:
            q = r["questions"].get(x["qid"])
            if q:
                yield r["key"], q, x


def value(field, v):
    if field in INTS:
        return int(str(v).strip())
    if field in LISTS:
        v = json.loads(v) if isinstance(v, str) else v
        assert isinstance(v, list), v
        return v
    return v


def summary(path):
    recs = load(path)
    from collections import Counter
    c = Counter(x["verdict"] for _, _, x in flat(recs))
    ans = sum(1 for _, q, x in flat(recs) if any(ch["field"] == "correct_index" for ch in x.get("changes", [])))
    print(f"{len(recs)} songs, {sum(not r.get('ok') for r in recs)} failed; verdicts {dict(c)}; "
          f"{ans} proposed answer changes")
    for r in recs:
        if not r.get("ok"):
            print("FAILED", r["key"], r.get("error"))


def show(i, key, q, x):
    shown = q.get("question_long") or q["question"]
    try:
        ans = q["choices"][q["correct_index"]]
    except Exception:
        ans = "?"
    out = [f"#{i} [{x['verdict']}/{x['basis']}] {key} | qid {x['qid']}",
           f"  Q: {shown}  {q['choices']} -> {ans!r}" + (f"  yr {q.get('release_year')}" if q.get("release_year") else "")]
    if q["question"] != shown:
        out.append(f"  LED: {q['question']}")
    out.append(f"  H: {q.get('headline')} | F: {q.get('full')}")
    if q.get("correction"):
        out.append(f"  C: {q.get('correction')} | {q.get('correction_short')}")
    out.append(f"  PROBLEM: {x['problem']}")
    out.append(f"  EVIDENCE: {x['evidence']}")
    for ch in x.get("changes", []):
        out.append(f"  -> {ch['field']} = {ch['value']}")
    return "\n".join(out)


def listing(path, verdict, start=0, count=40):
    items = [t for t in flat(load(path)) if t[2]["verdict"] == verdict]
    for i, t in enumerate(items[start:start + count], start):
        print(show(i, *t))
    print(f"-- {len(items)} '{verdict}' items total")


def apply(path, dec_path, write):
    want = {}
    for _, q, x in flat(load(path)):
        want[x["qid"]] = x
    dec = json.load(open(dec_path, encoding="utf-8"))
    cpath = os.path.join(ROOT, "track_cache.json")
    cache = json.load(open(cpath, encoding="utf-8"))
    now, n, removed, log = time.time(), 0, 0, []
    for key, lst in cache.items():
        if not isinstance(lst, list):
            continue
        keep = []
        for q in lst:
            qid = q.get("qid") if isinstance(q, dict) else None
            d = dec.get(qid)
            if d is None or d == "reject":
                keep.append(q); continue
            if d == "remove":
                removed += 1; log.append(f"REMOVED {key} | {q.get('question_long') or q.get('question')}")
                continue
            ch = {c["field"]: value(c["field"], c["value"]) for c in want[qid]["changes"]} if d == "accept" else \
                 {f: value(f, v) for f, v in d.items()}
            new = dict(q); new.update(ch)
            if "choices" in ch or "correct_index" in ch:
                assert 0 <= new["correct_index"] < len(new["choices"]), (qid, new)
            if new.get("choices_long") and len(new["choices_long"]) != len(new["choices"]):
                new.pop("choices_long")
            if new.get("correct_index") != 1 or new.get("choices") != ["True", "False"]:
                if new.get("choices") == ["True", "False"]:
                    new["correction"] = ""; new["correction_short"] = ""
            note = "fact-checked vs Wikipedia: " + "; ".join(f"{k} -> {str(v)[:80]}" for k, v in ch.items())
            a = new["audit"] = dict(new.get("audit") or {})
            a["history"] = (list(a.get("history") or []) + [{"ts": now, "who": WHO, "action": "edited", "note": note[:300]}])[-30:]
            a.update(stage="audited_corrected", by=WHO, ts=now, note=(want[qid]["problem"] or "")[:300])
            keep.append(new); n += 1
            log.append(f"FIXED {key} | {note[:200]}")
        lst[:] = keep
    print("\n".join(log))
    print(f"{n} questions changed, {removed} removed")
    if write:
        b = f"{cpath}.before-wiki-audit-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(cpath, b)
        with open(cpath + ".tmp", "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(cpath + ".tmp", cpath)
        print("saved; backup", b)


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[0] == "summary":
        summary(a[1])
    elif a[0] == "list":
        listing(a[1], a[2], int(a[3]) if len(a) > 3 else 0, int(a[4]) if len(a) > 4 else 40)
    elif a[0] == "apply":
        apply(a[1], a[2], "--write" in a)
