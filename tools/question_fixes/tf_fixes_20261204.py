"""Fixes for wrong false-T/F questions found 2026-12-04. Line numbers = the review list order.
Usage: python tf_fixes.py <review list> <track_cache.json> [--write]"""
import json, sys, time, shutil, os
FLIP_TRUE = {71: "If You Had My Love was #1 for five weeks in 1999 -- her debut and first #1",
             120: "Caribbean Queen won the 1985 Grammy for Best Male R&B Vocal Performance",
             173: "Take My Breath Away won the 1987 Oscar for Best Original Song",
             158: "George Michael wrote and produced Freedom! '90 on his own",
             126: "Hank Williams wrote Hey, Good Lookin' by himself",
             75: "Annie Lennox is the song's only credited writer",
             19: "Guitarist Kimberley Rew wrote it, and the band recorded it first"}
FIX = {  # line: dict of new fields
    85: {"correction": "As lead artist, his first #1 was 'Gold Digger' (2005)"},
    152: {"correction": "Her first #1 was 'SOS' (2006); this one peaked at #3"},
    65: {"correction": "'Waterloo' was ABBA's first UK #1, in 1974"},
    35: {"correction": "It peaked at #33; Luther never topped the Hot 100", "correction_short": "Peaked #33"},
    37: {"question": "T/F: Russell Hitchcock wrote 'Lost In Love'.",
         "question_long": "T/F: Air Supply's Russell Hitchcock wrote 'Lost In Love'.",
         "correction": "Graham Russell wrote it; Hitchcock sings lead", "correction_short": "Graham Russell"},
    73: {"correction": "Rodney Jerkins' team wrote it with Toni Estes and Isaac Phillips"},
    77: {"correction": "It peaked at #17 in the US", "correction_short": "Peaked #17"},
    72: {"correction": "It began as a 1987 Christmas single, reworked for the film", "correction_short": "Christmas song"},
    162: {"correction": "Her first #1 was 'You're Makin' Me High', earlier in 1996"},
    166: {"correction": "His first #1 was 'Nice & Slow' (1998)"},
    81: {"question": "T/F: Smokey Robinson wrote 'My Girl' entirely by himself.",
         "question_long": "T/F: Smokey Robinson wrote 'My Girl' entirely by himself.",
         "correction": "He co-wrote it with fellow Miracle Ronald White", "correction_short": "Co-written"},
    78: {"correction": "Written by Buzz Cason and Mac Gayden"},
    54: {"correction": "Written by Steve Kipner, David Frank and Pam Sheyne"},
    104: {"correction": "Written by Jessie J, Dr. Luke and Claude Kelly"},
    31: {"correction": "Co-written by Hall, Warren Pash, Sara Allen and Janna Allen"},
    62: {"correction": "Mark James wrote it; B.J. Thomas had the first hit, in 1968"},
    66: {"correction": "Bobby Day had the original (1958); Michael Jackson covered it in 1972"},
    64: {"correction": "The Clovers had the original (1959); Leiber and Stoller wrote it"},
    105: {"correction": "It peaked at #8; their first #1 was 'Babe' (1979)"},
    137: {"correction": "It peaked at #12; her first #1 was 'Wild Angels' (1995)", "correction_short": "Peaked #12"},
    151: {"correction": "It peaked at #3; their only #1 was 'Shining Star' (1975)"},
    165: {"correction": "Written by George Merrill, Shannon Rubicam and Narada Michael Walden"},
    172: {"correction": "It didn't win Song of the Year; it was a #1 hit"},
    36: {"correction": "It never won a Grammy"},
    136: {"correction": "Grace's brother-in-law Darby Slick wrote it"},
}
lines = open(sys.argv[1], encoding="cp1252", errors="replace").read().splitlines()
qid_of = {i: l.split("|")[0] for i, l in enumerate(lines, 1) if l.strip()}
path = sys.argv[2]
cache = json.load(open(path, encoding="utf-8"))
now, WHO, n = time.time(), "Claude Code (Opus 5.5)", 0
want = {qid_of[i]: ("flip", why) for i, why in FLIP_TRUE.items()}
want.update({qid_of[i]: ("fix", f) for i, f in FIX.items()})
for key, lst in cache.items():
    if not isinstance(lst, list): continue
    for j, q in enumerate(lst):
        if not isinstance(q, dict) or q.get("qid") not in want: continue
        kind, what = want.pop(q["qid"])
        assert q["choices"] == ["True", "False"] and q["correct_index"] == 1, q["qid"]
        new = dict(q)
        if kind == "flip":
            new.update(correct_index=0, correction="", correction_short="")
            note = f"answer is True, not False: {what}"
        else:
            new.update(what)
            note = "fixed: " + "; ".join(f"{k} -> {v}" for k, v in what.items())
        if isinstance(new.get("audit"), dict):
            a = new["audit"] = dict(new["audit"])
            a["history"] = list(a.get("history") or []) + [{"ts": now, "who": WHO, "action": "edited", "note": note[:300]}]
            del a["history"][:-30]
        print(f"{q['qid']} {kind}: {(new.get('question_long') or new['question'])[:70]} | {note[:90]}")
        lst[j] = new; n += 1
assert not want, f"not found: {want}"
print(n, "questions changed")
if "--write" in sys.argv:
    b = f"{path}.before-tf-fixes-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(path, b)
    json.dump(cache, open(path + ".tmp", "w", encoding="utf-8")); os.replace(path + ".tmp", path)
    print("saved; backup", b)
