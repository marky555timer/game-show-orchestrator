"""Builds audio/gameMusic/simon_intro_cues.json -- the Simon intro jingle's choreography (2026-12-14).

Word times come from a Whisper transcription of simon.wav (small.en + medium.en, word timestamps), with
phrase-initial words corrected from vocal-band onsets, then snapped to the 16th-note grid of librosa's
beat track (112 BPM). The TV video (tools/simon_intro/show.html), the LED panels
(graphics/matrix_canvas.py::_render_simon_intro_show) and the pad lights / marquee / physical buttons
(drivers/simon_engine.py) all read this one file.
"""
import json, os

BEATS = [0.859, 1.37, 1.904, 2.438, 2.995, 3.529, 4.063, 4.621, 5.155, 5.689, 6.223, 6.757, 7.291, 7.825, 8.382,
         8.916, 9.451, 9.985, 10.519, 11.076, 11.61, 12.144, 12.678, 13.235, 13.769, 14.303, 14.814, 15.372, 15.906,
         16.463, 16.974, 17.531, 18.065, 18.599, 19.133, 19.691, 20.225, 20.759, 21.293, 21.85, 22.361, 22.895,
         23.429, 23.963, 24.497, 25.054, 25.588, 26.122, 26.657, 27.191, 27.725, 28.259]
P = (BEATS[-1] - BEATS[0]) / (len(BEATS) - 1)
while BEATS[-1] < 33:
    BEATS.append(round(BEATS[-1] + P, 3))
while BEATS[0] > 0:
    BEATS.insert(0, round(BEATS[0] - P, 3))
GRID = []
for a, b in zip(BEATS, BEATS[1:]):
    GRID += [a + (b - a) * k / 4 for k in range(4)]


def snap(t):
    return round(min(GRID, key=lambda g: abs(g - t)), 3)


G, R, Y, B = 0, 1, 2, 3
ALL = (0, 1, 2, 3)
# (line text, style, [(word, time, pads)])  style: "super" lower-third, "placard" hanging marquee sign
LINES = [
    ("SIMON, LET'S DO IT!", "super", [("SIMON,", 0.91, (G,)), ("LET'S", 1.86, (R,)), ("DO", 2.34, (Y,)), ("IT!", 2.60, (B,))]),
    ("THE FUN IS IN THE CHALLENGE", "super", [("THE", 2.92, (G,)), ("FUN", 3.44, (R,)), ("IS", 3.60, (Y,)), ("IN", 3.74, (B,)),
                                              ("THE", 3.86, (G,)), ("CHALLENGE", 4.04, ALL)]),
    ("SIMON, TAKE THE SIMON CHALLENGE", "placard", [("SIMON,", 4.68, ALL), ("TAKE", 5.38, (G,)), ("THE", 5.64, (R,)),
                                                    ("SIMON", 5.88, (Y,)), ("CHALLENGE", 6.08, (B,))]),
    ("SIMON, THE SIMON CHALLENGE", "placard", [("SIMON,", 6.82, ALL), ("THE", 7.46, (R,)), ("SIMON", 7.64, (Y,)),
                                               ("CHALLENGE", 8.14, ALL)]),
    ("YOU GOTTA REPEAT THE PATTERNS", "super", [("YOU", 8.97, (G,)), ("GOTTA", 9.40, (R,)), ("REPEAT", 9.58, (G,)),
                                                ("THE", 9.94, (Y,)), ("PATTERNS", 10.14, (B,))]),
    ("OF COLORED LIGHTS AND SOUNDS", "super", [("OF", 10.46, (R,)), ("COLORED", 10.70, (Y,)), ("LIGHTS", 10.93, ALL),
                                               ("AND", 11.26, (G,)), ("SOUNDS", 11.50, (B,))]),
    ("THE LONGER YOU PLAY,", "super", [("THE", 12.20, (G,)), ("LONGER", 12.84, (R,)), ("YOU", 13.10, (Y,)), ("PLAY,", 13.28, (B,))]),
    ("THE MORE CHALLENGING THE PATTERN GETS", "super", [("THE", 13.80, ()), ("MORE", 13.90, ()), ("CHALLENGING", 14.04, ()),
                                                        ("THE", 14.56, ()), ("PATTERN", 14.78, ()), ("GETS", 15.00, ALL)]),
    ("THE WINNER'S THE ONE", "super", [("THE", 15.43, ()), ("WINNER'S", 16.10, ()), ("THE", 16.47, ()), ("ONE", 16.60, ())]),
    ("WHO KEEPS IT GOING THE LONGEST", "super", [("WHO", 16.75, ()), ("KEEPS", 16.87, ()), ("IT", 17.08, ()), ("GOING", 17.24, ()),
                                                 ("THE", 17.42, ()), ("LONGEST", 17.62, ALL)]),
    ("IF YOU MISS, YOU GET THE RAZZ", "super", [("IF", 18.10, (R,)), ("YOU", 18.57, (R,)), ("MISS,", 18.75, ()),
                                                ("YOU", 19.47, (R,)), ("GET", 19.64, (R,)), ("THE", 19.78, (R,)), ("RAZZ!", 20.02, ())]),
    ("AND YOU'RE HISTORY", "super", [("AND", 20.45, ()), ("YOU'RE", 20.85, ()), ("HISTORY", 21.10, ())]),
    ("OH YEAH!", "super", [("OH", 21.90, ALL), ("YEAH!", 22.66, ALL)]),
    ("THE FUN IS IN THE CHALLENGE", "placard", [("THE", 23.80, (G,)), ("FUN", 23.96, (R,)), ("IS", 24.08, (Y,)), ("IN", 24.20, (B,)),
                                                ("THE", 24.34, (G,)), ("CHALLENGE", 24.48, ALL)]),
    ("SIMON, TAKE THE SIMON CHALLENGE", "placard", [("SIMON,", 24.85, ALL), ("TAKE", 25.60, (G,)), ("THE", 26.10, (R,)),
                                                    ("SIMON", 26.30, (Y,)), ("CHALLENGE", 26.52, (B,))]),
]
FINALE_SIMONS = [(26.97, (G,)), (27.56, (R,)), (28.12, (Y,)), (28.56, (B,)), (29.08, (G, R)), (29.70, (Y, B))]
FINAL_HIT = 30.46

FX = {  # effect windows the renderers key off
    "curtain_open": [0.0, 0.9],
    "fly_in": [0.0, None],          # end = landing
    "speed": [13.80, 15.0],         # pattern speeds up
    "winner": [15.40, 18.0],
    "miss": [18.75, 20.0],
    "razz": [20.02, 20.45],
    "history": [21.10, 21.85],      # the vaudeville hook yanks it offstage
    "oh_yeah": [21.90, 23.45],
    "finale": [26.97, None],
    "final": [None, None],
    "curtain_close": [31.75, 32.6],
    "end": 32.8,
}

lines, hits = [], []
for li, (text, style, words) in enumerate(LINES):
    ws = []
    for w, t, pads in words:
        st = snap(t)
        ws.append({"w": w, "t": st})
        if pads:
            hits.append({"t": st, "d": 0.42 if len(pads) == 4 else 0.3, "pads": list(pads)})
    lines.append({"text": text, "style": style, "words": ws})
for i in range(len(lines)):
    nxt = lines[i + 1]["words"][0]["t"] if i + 1 < len(lines) else snap(FINALE_SIMONS[0][0])
    lines[i]["end"] = round(max(lines[i]["words"][-1]["t"] + 0.5, min(nxt, lines[i]["words"][-1]["t"] + 1.6)), 3)
    if i + 1 < len(lines):
        lines[i]["end"] = min(lines[i]["end"], nxt)

land = snap(1.43)
hits.append({"t": land, "d": 0.42, "pads": list(ALL)})
# speed-up: the pattern runs on 16ths, then 32nds, through "THE MORE CHALLENGING THE PATTERN GETS"
order = [G, R, B, Y]
t, k = snap(13.80), 0
while t < snap(15.0) - 0.02:
    step = P / 4 if t < 14.5 else P / 8
    hits.append({"t": round(t, 3), "d": step * 0.8, "pads": [order[k % 4]]})
    t += step; k += 1
# winner: a clockwise chase on 8ths
t, k = snap(15.43), 0
while t < snap(17.62) - 0.05:
    hits.append({"t": round(t, 3), "d": P / 2 * 0.8, "pads": [order[k % 4]]})
    t += P / 2; k += 1
# miss: red buzz flicker on 16ths through the razz
t = snap(18.75)
while t < snap(20.45):
    hits.append({"t": round(t, 3), "d": P / 8, "pads": [R]})
    t += P / 4
# oh yeah: everything on 8ths
t = snap(21.90)
while t < 23.45:
    hits.append({"t": round(t, 3), "d": P / 4, "pads": list(ALL)})
    t += P / 2
fin = []
for t, pads in FINALE_SIMONS:
    st = snap(t); fin.append(st)
    hits.append({"t": st, "d": 0.4, "pads": list(pads)})
fh = snap(FINAL_HIT)
hits.append({"t": fh, "d": 0.6, "pads": list(ALL)})
t, k = fh + P, 0     # victory chase until the curtain
while t < FX["curtain_close"][0]:
    hits.append({"t": round(t, 3), "d": P / 2 * 0.8, "pads": [order[k % 4]]})
    t += P / 2; k += 1
hits.sort(key=lambda h: h["t"])
FX["fly_in"][1] = land
FX["finale"][1] = fh
FX["final"] = [fh, FX["curtain_close"][1]]
for k2 in ("speed", "winner", "miss", "razz", "history", "oh_yeah", "curtain_close"):
    FX[k2] = [snap(FX[k2][0]), snap(FX[k2][1])]

out = {"song": "simon.wav", "length": 32.806, "bpm": round(60 / P, 2), "beats": BEATS, "land": land,
       "lines": lines, "finale_simons": fin, "final_hit": fh, "hits": hits, "fx": FX}
p = os.path.join(os.path.dirname(__file__), "..", "..", "audio", "gameMusic", "simon_intro_cues.json")
with open(p, "w", encoding="utf-8") as f:
    json.dump(out, f, indent=1)
print("lines", len(lines), "hits", len(hits), "land", land, "final", fh, "bpm", out["bpm"])
for l in lines:
    print(f'{l["words"][0]["t"]:6.2f}-{l["end"]:6.2f} {l["style"]:7s} {l["text"]}')
