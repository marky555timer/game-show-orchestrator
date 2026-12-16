"""Low-cost accuracy audit: Claude Sonnet 5.5 checks each song's questions against
that song's and artist's Wikipedia text (fetched free by wiki_context.py).
Runs on the Message Batches API (half price). Writes results only; never edits
track_cache.json.

    python wiki_audit.py estimate
    python wiki_audit.py live <out.jsonl> --songs "key1|key2"   (small quality check, full price)
    python wiki_audit.py submit                                 (whole bank -> batch id in batch_id.txt)
    python wiki_audit.py status
    python wiki_audit.py fetch <out.jsonl>
"""
import json, os, sys
import anthropic

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from web_audit import load_cache, songs_with_questions, FIELDS  # noqa: E402
from wiki_context import CACHE, slug  # noqa: E402

MODEL = "claude-sonnet-5-5"
IN_PRICE, OUT_PRICE = 2.0, 10.0          # $/MTok, full price; batch is half
BATCH_FILE = os.path.join(HERE, "batch_id.txt")

SYSTEM = """You fact-check a paid, live music-trivia show. Each question is shown on LED signs and players' phones, and the marked answer is announced to the room as fact. Errors in front of a paying room are unacceptable. Earlier checks from memory missed subtle errors: wrong chart peaks, a wrong "first #1", incomplete songwriter credits, original vs. cover, award wins vs. nominations, "true" statements marked false, wrong producers, "debut single" when it wasn't. So do not trust memory. Check every claim against the SOURCE TEXT provided (Wikipedia wikitext for the song and the artist; infoboxes and chart tables count). The articles were matched automatically and may occasionally be the wrong song or artist; if so, ignore them.

For each question check:
1. Is the marked answer correct, and is exactly one choice defensible? A wrong choice that is also true is a problem. So is an ambiguous question (US vs UK chart, single vs album year, original vs cover).
2. True/False: is the statement really true or false as marked? "first", "only", "entirely", "biggest", "debut" and "#1" must be literally right.
3. Every checkable claim in the headline, the factoid ("full"), the correction and correction_short: chart positions, years, writers, producers, featured artists, awards, "biggest hit", "debut single", which album. Puffery like "iconic" is fine.
4. The long (phone) wording must ask the same thing as the short (LED) wording and add no wrong detail.
5. release_year, if present, must be this recording's original release year.

Verdicts:
- "ok": every checkable claim is confirmed by the source text, or is common knowledge you are certain of (e.g. who was US president in a given year).
- "fix": something is wrong or misleading, and the source text shows the truth. Give the smallest change that makes it right, and keep the style and length limits: LED question <= 48 chars, headline <= 40, full <= 200, correction <= 100, correction_short <= 2 words. A changed choices list must keep the same number of items. correct_index is 0-based.
- "remove": the question can't be made reliably correct (sources disagree, or it is not about this song or artist).
- "unverified": the source text doesn't cover a key claim and you are not certain of it. Say exactly which claim needs checking.

Be strict but not pedantic: style and rounding are not errors. Quote the deciding fact from the source in "evidence"."""

SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["results"],
    "properties": {"results": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["qid", "verdict", "problem", "evidence", "basis", "changes"],
        "properties": {
            "qid": {"type": "string"},
            "verdict": {"type": "string", "enum": ["ok", "fix", "remove", "unverified"]},
            "problem": {"type": "string"},
            "evidence": {"type": "string"},
            "basis": {"type": "string", "enum": ["song_article", "artist_article", "common_knowledge", "none"]},
            "changes": {"type": "array", "items": {
                "type": "object", "additionalProperties": False, "required": ["field", "value"],
                "properties": {"field": {"type": "string", "enum": list(FIELDS)},
                               "value": {"type": "string", "description": "new value; lists as JSON arrays, numbers as digits"}}}},
        }}}},
}


def context(key):
    p = os.path.join(CACHE, slug(key) + ".json")
    r = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
    parts = []
    if r.get("song"):
        parts.append(f"=== SOURCE: Wikipedia article \"{r['song_title']}\" ===\n{r['song']}")
    if r.get("artist"):
        parts.append(f"=== SOURCE: Wikipedia article \"{r['artist_title']}\" (start of article) ===\n{r['artist']}")
    return "\n\n".join(parts) or "=== NO SOURCE TEXT FOUND for this song or artist ==="


def user_msg(key, qs):
    artist, _, title = key.partition(" - ")
    lines = [context(key), "", f"Song file: artist \"{artist}\", title \"{title}\" (from the file's tags).",
             "Questions (JSON, one per line):"]
    for q in qs:
        d = {f: q[f] for f in FIELDS if q.get(f) not in (None, "", [])}
        try:
            d["marked_answer"] = q["choices"][q["correct_index"]]
        except Exception:
            d["marked_answer"] = None
        lines.append(json.dumps({"qid": q["qid"], **d}, ensure_ascii=False))
    lines.append("\nReturn one result per question.")
    return "\n".join(lines)


def params(key, qs):
    return dict(model=MODEL, max_tokens=16000, system=SYSTEM,
                messages=[{"role": "user", "content": user_msg(key, qs)}],
                output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}})


def items():
    return list(songs_with_questions(load_cache()))


def snapshot(qs):
    return {q["qid"]: {f: q.get(f) for f in FIELDS} for q in qs}


def estimate():
    its = items()
    chars = sum(len(SYSTEM) + len(user_msg(k, qs)) for k, qs in its)
    tin = chars / 3.6
    tout = len(its) * 2500          # results + medium-effort thinking, generous
    full = tin / 1e6 * IN_PRICE + tout / 1e6 * OUT_PRICE
    nosrc = sum(1 for k, _ in its if "NO SOURCE" in context(k))
    print(f"{len(its)} songs, ~{tin/1e6:.1f}M input tok, ~{tout/1e6:.1f}M output tok; "
          f"full ${full:.2f}, batch ${full/2:.2f}; {nosrc} songs with no source text")


def live(out, only):
    c = anthropic.Anthropic()
    tot = 0.0
    for k, qs in items():
        if k not in only:
            continue
        r = c.messages.create(**params(k, qs))
        cost = r.usage.input_tokens / 1e6 * IN_PRICE + r.usage.output_tokens / 1e6 * OUT_PRICE
        tot += cost
        res = json.loads(next(b.text for b in r.content if b.type == "text"))["results"]
        with open(out, "a", encoding="utf-8") as f:
            f.write(json.dumps({"key": k, "ok": True, "results": res, "questions": snapshot(qs),
                                "usage": {"in": r.usage.input_tokens, "out": r.usage.output_tokens}}, ensure_ascii=False) + "\n")
        print(f"${cost:.3f} {k}: {sum(x['verdict'] != 'ok' for x in res)}/{len(qs)} flagged")
    print(f"total ${tot:.2f}")


def submit():
    its = items()
    reqs = [{"custom_id": f"s{i}", "params": params(k, qs)} for i, (k, qs) in enumerate(its)]
    json.dump({f"s{i}": k for i, (k, _) in enumerate(its)}, open(os.path.join(HERE, "batch_keys.json"), "w", encoding="utf-8"))
    b = anthropic.Anthropic().messages.batches.create(requests=reqs)
    open(BATCH_FILE, "w").write(b.id)
    print("submitted", b.id, len(reqs), "requests")


def status():
    b = anthropic.Anthropic().messages.batches.retrieve(open(BATCH_FILE).read().strip())
    print(b.processing_status, b.request_counts)


def fetch(out):
    c = anthropic.Anthropic()
    keys = json.load(open(os.path.join(HERE, "batch_keys.json"), encoding="utf-8"))
    qmap = dict(items())
    tin = tout = 0
    with open(out, "w", encoding="utf-8") as f:
        for r in c.messages.batches.results(open(BATCH_FILE).read().strip()):
            k = keys[r.custom_id]
            rec = {"key": k, "ok": False, "questions": snapshot(qmap.get(k, []))}
            if r.result.type == "succeeded":
                m = r.result.message
                tin += m.usage.input_tokens; tout += m.usage.output_tokens
                try:
                    rec["results"] = json.loads(next(b.text for b in m.content if b.type == "text"))["results"]
                    rec["ok"] = True
                except Exception as e:
                    rec["error"] = f"parse: {e}; stop={m.stop_reason}"
            else:
                rec["error"] = r.result.type
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"cost ${(tin / 1e6 * IN_PRICE + tout / 1e6 * OUT_PRICE) / 2:.2f} (batch)")


if __name__ == "__main__":
    a = sys.argv[1:]
    {"estimate": lambda: estimate(), "submit": lambda: submit(), "status": lambda: status(),
     "fetch": lambda: fetch(a[1]),
     "live": lambda: live(a[1], set(a[a.index("--songs") + 1].split("|")))}[a[0]]()
