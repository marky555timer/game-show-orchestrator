"""Build a click-through review page for wiki_audit proposals.

    python build_review_page.py <results.jsonl> <out.html> [answers|remove|unverified|wording]

answers   -> 'fix' items that change correct_index / choices / choices_long (default)
remove    -> 'remove' verdicts
unverified-> 'unverified' verdicts
wording   -> 'fix' items that leave the answer alone

The page keeps decisions in the browser (localStorage) and downloads a
decisions.json that `wiki_review.py apply` reads.
"""
import json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from wiki_review import load, flat  # noqa: E402

ANSWER_FIELDS = {"correct_index", "choices", "choices_long"}


def pick(kind, x):
    fs = {c["field"] for c in x.get("changes", [])}
    if kind == "answers":
        return x["verdict"] == "fix" and bool(fs & ANSWER_FIELDS)
    if kind == "wording":
        return x["verdict"] == "fix" and not (fs & ANSWER_FIELDS)
    return x["verdict"] == kind


def main():
    src, out = sys.argv[1], sys.argv[2]
    kind = sys.argv[3] if len(sys.argv) > 3 else "answers"
    dpath = os.path.join(HERE, "drafted_corrections.json")
    drafts = json.load(open(dpath, encoding="utf-8")) if os.path.exists(dpath) else {}
    items = []
    for key, q, x in flat(load(src)):
        if not pick(kind, x):
            continue
        items.append({"key": key, "qid": x["qid"], "verdict": x["verdict"], "basis": x.get("basis"),
                      "problem": x.get("problem", ""), "evidence": x.get("evidence", ""),
                      "changes": list(x.get("changes", [])), "q": q})
        d = drafts.get(x["qid"])
        if d:
            have = {c["field"] for c in items[-1]["changes"]}
            items[-1]["changes"] += [{"field": f, "value": v, "drafted": True}
                                     for f, v in d.items() if not f.startswith("_") and f not in have]
            items[-1]["drafted"] = True
            items[-1]["note"] = d.get("_note", "")
    tpl = open(os.path.join(HERE, "review_page_template.html"), encoding="utf-8").read()
    html = (tpl.replace("__DATA__", json.dumps(items, ensure_ascii=False).replace("</", "<\\/"))
               .replace("__KIND__", kind).replace("__COUNT__", str(len(items))))
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"{len(items)} items -> {out}")


if __name__ == "__main__":
    main()
