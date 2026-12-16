"""Web-verified accuracy audit of the question bank (2026-12-04).

Every song's questions go to Claude Opus 5.5 with web search. It checks every
claim a player sees (question, choices, marked answer, headline, factoid,
correction, short correction, year) against reliable sources and reports a
verdict per question. Nothing is written to track_cache.json here; results go
to a JSONL file for review (apply step is separate).

    python tools/question_fixes/web_audit.py run  <out.jsonl> [--limit N] [--workers 6] [--songs key1,key2]
    python tools/question_fixes/web_audit.py cost <out.jsonl>
"""
import json, os, re, sys, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
import anthropic

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
MODEL = "claude-opus-5-5"
FIELDS = ("question", "choices", "question_long", "choices_long", "correct_index",
          "headline", "full", "correction", "correction_short", "release_year")

SYSTEM = """You fact-check a paid, live music-trivia show. Every question is shown on LED signs and players' phones, and the marked answer is announced to the room as fact. An error in front of a paying room is unacceptable, and earlier AI checks from memory missed subtle errors (wrong chart peaks, wrong "first #1", incomplete songwriter credits, original vs. cover, award wins vs. nominations, "true" statements marked false). So do NOT trust your memory: verify every factual claim with web search.

Source quality: prefer Billboard / Official Charts Company / RIAA / Grammy.com / Oscars.org / BMI or ASCAP repertoire / the artist's official material / well-cited Wikipedia articles (check the cited facts, not just the lead). Weigh sources against each other when they disagree.

For each question check:
1. Is the marked answer correct? Is exactly one choice defensible? (A wrong choice that is ALSO true, or a question that is ambiguous e.g. US vs UK chart, single vs album release year, original vs cover, counts as a problem.)
2. True/False: is the statement really true or false as marked? Words like "first", "only", "entirely", "biggest", "debut", "#1" must be literally right.
3. Every claim in the headline, factoid ("full"), correction and correction_short. Puffery like "signature song" is fine; a checkable claim (chart position, year, writer, award, "biggest hit", "debut single") must be right.
4. The long (phone) wording must ask the same thing as the short (LED) wording and add no wrong detail.
5. release_year, if present, should be the song's original release year (of this recording).

Verdicts:
- "ok": everything verified correct.
- "fix": something is wrong or misleading; give the corrected field values (keep the style: LED question <= 48 chars, headline <= 40, full <= 200, correction <= 100, correction_short <= 2 words / 20 chars; choices keep the same count; correct_index 0-based). Prefer the smallest change that makes it right. If the marked answer is wrong, the fix may simply change correct_index (and correction fields).
- "remove": the question cannot be made reliably correct (fact genuinely disputed between good sources, or not about this song/artist).
- "unsure": you could not verify after searching.

Be strict but not pedantic: rounding-level or stylistic issues are not errors. Report only real factual problems."""

OUT_SPEC = """After researching, end your reply with ONE JSON block in ```json fences, an array with one object per question, in this shape:
[{"qid": "...", "verdict": "ok|fix|remove|unsure", "problem": "what is wrong, specific (empty if ok)", "evidence": "the verified fact and where it comes from (<= 40 words)", "sources": ["url", ...], "changes": {"field": new_value, ...}}]
"changes" only for verdict "fix"; use only these fields: question, choices, question_long, choices_long, correct_index, headline, full, correction, correction_short, release_year."""


def load_cache():
    return json.load(open(os.path.join(ROOT, "track_cache.json"), encoding="utf-8"))


def songs_with_questions(cache):
    for key, lst in cache.items():
        if not isinstance(lst, list):
            continue
        qs = [q for q in lst if isinstance(q, dict) and q.get("question") and q.get("qid")]
        if qs:
            yield key, qs


def song_prompt(key, qs):
    artist, _, title = key.partition(" - ")
    parts = [f"Song file: artist \"{artist}\", title \"{title}\" (from the music file's tags/name; "
             "this is the recording played before the questions).", "", "Questions:"]
    for q in qs:
        d = {f: q[f] for f in FIELDS if q.get(f) not in (None, "", [])}
        try:
            d["marked_answer"] = q["choices"][q["correct_index"]]
        except Exception:
            d["marked_answer"] = None
        parts.append(json.dumps({"qid": q["qid"], **d}, ensure_ascii=False))
    parts += ["", OUT_SPEC]
    return "\n".join(parts)


def parse_json(text):
    blocks = re.findall(r"```json\s*(.*?)```", text, re.S)
    for b in reversed(blocks):
        try:
            return json.loads(b)
        except Exception:
            pass
    m = text.rfind("[")
    while m >= 0:
        try:
            return json.loads(text[m:text.rfind("]") + 1])
        except Exception:
            m = text.rfind("[", 0, m)
    raise ValueError("no JSON in reply")


def audit_song(client, key, qs):
    msgs = [{"role": "user", "content": song_prompt(key, qs)}]
    usage = {"in": 0, "out": 0, "cache_r": 0, "cache_w": 0, "searches": 0, "fetches": 0}
    for _ in range(6):
        with client.beta.messages.stream(
            model=MODEL, max_tokens=64000, system=SYSTEM, messages=msgs,
            thinking={"type": "adaptive"}, output_config={"effort": "high"},
            tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 12},
                   {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 6}],
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        ) as s:
            r = s.get_final_message()
        u = r.usage
        usage["in"] += u.input_tokens or 0
        usage["out"] += u.output_tokens or 0
        usage["cache_r"] += getattr(u, "cache_read_input_tokens", 0) or 0
        usage["cache_w"] += getattr(u, "cache_creation_input_tokens", 0) or 0
        stu = getattr(u, "server_tool_use", None)
        if stu:
            usage["searches"] += getattr(stu, "web_search_requests", 0) or 0
            usage["fetches"] += getattr(stu, "web_fetch_requests", 0) or 0
        if r.stop_reason == "pause_turn":
            msgs = msgs + [{"role": "assistant", "content": r.content}]
            continue
        if r.stop_reason == "refusal":
            raise RuntimeError("refused")
        text = "".join(b.text for b in r.content if b.type == "text")
        return parse_json(text), usage, text
    raise RuntimeError("too many pause_turns")


def cost(u):
    return (u["in"] * 4 + u["out"] * 20 + u["cache_r"] * 0.2 + u["cache_w"] * 5) / 1e6 + u["searches"] * 0.01


def run(out, limit=None, workers=6, only=None):
    cache = load_cache()
    done = set()
    if os.path.exists(out):
        for line in open(out, encoding="utf-8"):
            try:
                rec = json.loads(line)
                if rec.get("ok"):
                    done.add(rec["key"])
            except Exception:
                pass
    todo = [(k, qs) for k, qs in songs_with_questions(cache) if k not in done and (not only or k in only)]
    if limit:
        todo = todo[:limit]
    print(f"{len(done)} songs already done, {len(todo)} to go", flush=True)
    client = anthropic.Anthropic(max_retries=6)
    lock = threading.Lock()
    total = {"cost": 0.0, "n": 0, "flag": 0}

    def one(item):
        key, qs = item
        t0 = time.time()
        try:
            res, usage, text = audit_song(client, key, qs)
            rec = {"key": key, "ok": True, "results": res, "usage": usage, "secs": round(time.time() - t0),
                   "questions": {q["qid"]: {f: q.get(f) for f in FIELDS} for q in qs}}
        except Exception as e:
            rec = {"key": key, "ok": False, "error": f"{type(e).__name__}: {e}"[:500]}
        with lock:
            with open(out, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            total["n"] += 1
            if rec["ok"]:
                c = cost(rec["usage"]); total["cost"] += c
                bad = [x for x in rec["results"] if x.get("verdict") != "ok"]
                total["flag"] += len(bad)
                print(f"[{total['n']}/{len(todo)}] ${c:.2f} (run ${total['cost']:.2f}) {key}: "
                      f"{len(bad)}/{len(qs)} flagged", flush=True)
            else:
                print(f"[{total['n']}/{len(todo)}] ERROR {key}: {rec['error']}", flush=True)

    with ThreadPoolExecutor(workers) as ex:
        for f in as_completed([ex.submit(one, it) for it in todo]):
            f.result()
    print(f"done: {total['n']} songs, {total['flag']} questions flagged, ${total['cost']:.2f}")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[0] == "run":
        lim = int(a[a.index("--limit") + 1]) if "--limit" in a else None
        w = int(a[a.index("--workers") + 1]) if "--workers" in a else 6
        only = set(a[a.index("--songs") + 1].split("|")) if "--songs" in a else None
        run(a[1], lim, w, only)
    elif a[0] == "cost":
        recs = [json.loads(l) for l in open(a[1], encoding="utf-8")]
        ok = [r for r in recs if r.get("ok")]
        print(len(ok), "ok,", len(recs) - len(ok), "errors, $%.2f" % sum(cost(r["usage"]) for r in ok))
