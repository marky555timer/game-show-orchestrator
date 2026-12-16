"""Renders the LED-board version of the Simon intro (graphics/matrix_canvas.py::_render_simon_intro_show)
on the PC, frame by frame, as red LED dots -- for checking it against the song without the rig.

    .venv/Scripts/python tools/simon_intro/render_led_preview.py OUT_DIR [fps] [t1,t2,...]

Writes OUT_DIR/f00000.png ... (or only the listed times). ffmpeg them together with simon.wav.
"""
import os
import sys

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import pygame  # noqa: E402

pygame.init()
pygame.display.set_mode((1, 1))
import config  # noqa: E402
from state import state  # noqa: E402
from graphics import matrix_canvas as mc  # noqa: E402
from drivers import simon_intro_show as sis  # noqa: E402

out = sys.argv[1]
fps = float(sys.argv[2]) if len(sys.argv) > 2 else 30.0
times = [float(x) for x in sys.argv[3].split(",")] if len(sys.argv) > 3 else None
os.makedirs(out, exist_ok=True)
assert sis.available(), "cue file not usable"

DOT, PAD_PX = 14, 40
W = config.MATRIX_WIDTH * DOT + 6 + PAD_PX * 2
H = 48 * DOT + 20 + PAD_PX * 2
# 16:9 canvas so it sits next to the TV video
CW, CH = 1920, 1080
scale = min((CW - 80) / W, (CH - 80) / H)
dot = pygame.Surface((DOT, DOT), pygame.SRCALPHA)
pygame.draw.circle(dot, (255, 40, 30), (DOT // 2, DOT // 2), DOT // 2 - 2)
off = pygame.Surface((DOT, DOT), pygame.SRCALPHA)
pygame.draw.circle(off, (45, 8, 8), (DOT // 2, DOT // 2), DOT // 2 - 2)
glow = pygame.Surface((DOT * 3, DOT * 3), pygame.SRCALPHA)
for r in range(DOT * 3 // 2, 0, -1):
    a = int(40 * (1 - r / (DOT * 1.5)) ** 2)
    pygame.draw.circle(glow, (255, 30, 20, a), (DOT * 3 // 2, DOT * 3 // 2), r)

state.mode = state.MODE_SIMON
state.simon_phase = "intro"
T0 = 1000.0
state.simon_intro_started_at = T0
n = len(times) if times else int(round(sis.length() * fps)) + 1
for f in range(n):
    el = times[f] if times else f / fps
    mc._render_simon_intro_show(T0 + el)
    board = pygame.Surface((W, H))
    board.fill((10, 10, 12))
    rows = [(0, 16), (20, 36), (40, 56)]       # the three real rows (the 4-px simulator seams are left out)
    for ri, (y0, y1) in enumerate(rows):
        for y in range(y0, y1):
            for x in range(config.MATRIX_WIDTH):
                on = mc.matrix_surface.get_at((x, y))[0] > 0
                px = PAD_PX + x * DOT + (x // 32) * 6
                py = PAD_PX + (ri * 16 + (y - y0)) * DOT + ri * 10
                if on:
                    board.blit(glow, (px - DOT, py - DOT))
                board.blit(dot if on else off, (px, py))
    canvas = pygame.Surface((CW, CH))
    canvas.fill((0, 0, 0))
    bw, bh = int(W * scale), int(H * scale)
    canvas.blit(pygame.transform.smoothscale(board, (bw, bh)), ((CW - bw) // 2, (CH - bh) // 2))
    pygame.image.save(canvas, os.path.join(out, f"f{f:05d}.png"))
    if f % 60 == 0:
        print(f"frame {f}/{n}", flush=True)
print("done", n)
