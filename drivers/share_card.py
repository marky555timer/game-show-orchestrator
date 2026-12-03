"""
Link-preview image for a night's shared results (2026-12-03, operator: "a way to share results on
Facebook etc." -- and everything share-related points at the main site for booking).

render(data) -> JPEG bytes, 1200x630 (the size Facebook / iMessage / X use for a large link preview):
the Triviacade logo, tonight's champion, the top five, the date + team count, and a footer
"Want Triviacade at your bar?  Book at triviacade.com".

drivers/results_archive.py renders it when the night's results are uploaded and sends it along;
triviacade.com/play/results.php stores it next to the results and names it as the page's og:image.
render_default() is the stand-in for a night without a card (cloudflare_redirect/play/share_default.jpg).

Fonts: assets/fonts (the two play.html uses). Characters those subsets don't have -- emoji, most
non-Latin letters -- are left out of the image; the results page itself still shows them.
"""
import io
import json
import os
import time

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "assets", "fonts")
LOGO = os.path.join(ROOT, "web", "static", "art", "logo.webp")
W, H = 1200, 630
BOOK_LINE = ("Want Triviacade at your bar?", "Book at triviacade.com")

INK = (19, 15, 42)
STAGE = (28, 22, 64)
RAIL = (58, 48, 128)
TEXT = (241, 238, 255)
MUTED = (185, 178, 222)
AMBER = (255, 178, 30)
PINK = (255, 77, 148)
CYAN = (70, 230, 255)

_glyphs = None


def _covered(text, font_file):
    """The text without characters the font subset can't draw (emoji etc.), spaces tidied."""
    global _glyphs
    if _glyphs is None:
        try:
            with open(os.path.join(FONTS, "glyphs.json"), encoding="utf-8") as f:
                _glyphs = {k: set(v) for k, v in json.load(f).items()}
        except (OSError, ValueError):
            _glyphs = {}
    have = _glyphs.get(font_file)
    if have is not None:
        text = "".join(c for c in text if c in have)
    return " ".join(text.split())


def _display(size):
    return ImageFont.truetype(os.path.join(FONTS, "DelaGothicOne.ttf"), size)


def _body(size, weight=600):
    f = ImageFont.truetype(os.path.join(FONTS, "Figtree.ttf"), size)
    try:
        f.set_variation_by_axes([weight])
    except Exception:
        pass
    return f


def _fit(draw, text, maker, max_w, start, smallest):
    """The largest font from `maker` (start..smallest) that fits the text in max_w."""
    size = start
    while size > smallest:
        f = maker(size)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 2
    return maker(smallest)


def _clip(draw, text, font, max_w):
    if draw.textlength(text, font=font) <= max_w:
        return text
    while text and draw.textlength(text + "...", font=font) > max_w:
        text = text[:-1]
    return text.rstrip() + "..."


def _spaced(draw, xy, text, font, fill, spacing):
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        x += draw.textlength(ch, font=font) + spacing
    return x


def _background():
    img = Image.new("RGB", (W, H), INK)
    glow = Image.new("RGB", (W, H), (0, 0, 0))
    g = ImageDraw.Draw(glow)
    g.ellipse((-260, -260, 520, 300), fill=(70, 50, 10))       # amber, top left
    g.ellipse((760, 260, 1500, 860), fill=(70, 18, 48))        # pink, bottom right
    g.ellipse((560, -300, 1300, 200), fill=(14, 46, 60))       # cyan, top right
    glow = glow.filter(ImageFilter.GaussianBlur(120))
    return ImageChops.add(img, glow)


def _logo(width):
    try:
        im = Image.open(LOGO).convert("RGBA")
    except OSError:
        return None
    return im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)


def _footer(img, draw):
    top = 548
    band = Image.new("RGB", (W, H - top))
    bd = ImageDraw.Draw(band)
    for x in range(W):                                          # amber -> pink
        t = x / (W - 1)
        bd.line([(x, 0), (x, H - top)], fill=tuple(round(a + (b - a) * t) for a, b in zip(AMBER, PINK)))
    img.paste(band, (0, top))
    f1, f2 = _display(30), _body(30, 800)
    a, b = BOOK_LINE
    wa, wb = draw.textlength(a, font=f1), draw.textlength(b, font=f2)
    gap = 26
    x = (W - (wa + gap + wb)) / 2
    y = top + (H - top) / 2
    draw.text((x, y), a, font=f1, fill=INK, anchor="lm")
    draw.text((x + wa + gap, y + 2), b, font=f2, fill=INK, anchor="lm")


def render(data):
    """JPEG bytes for one night's results (results_archive's snapshot dict); None if there's nothing to show."""
    players = sorted((data.get("players") or {}).values(), key=lambda p: p.get("rank", 0))
    if not players:
        return None
    img = _background()
    draw = ImageDraw.Draw(img)

    # Left: logo, kicker, champion, their line
    logo = _logo(400)
    if logo:
        img.paste(logo, (56, 40), logo)
    left_w = 560
    _spaced(draw, (62, 190), "TONIGHT'S CHAMPIONS", _display(18), CYAN, 4)
    champ = _covered(players[0].get("name") or "", "DelaGothicOne.ttf") or "Team " + str(players[0].get("rank", 1))
    f = _fit(draw, champ, _display, left_w, 76, 40)
    if draw.textlength(champ, font=f) > left_w:                 # still too long at the smallest size: clip
        champ = _clip(draw, champ, f, left_w)
    draw.text((58, 228), champ, font=f, fill=AMBER)
    w = players[0]
    line = f"{w.get('score', 0):,} points"
    if w.get("asked"):
        line += f"  ·  {w.get('correct', 0)}/{w.get('asked')} right"
    draw.text((62, 336), line, font=_body(30, 700), fill=TEXT)
    when = time.strftime("%A, %b ", time.localtime(data.get("ended_at") or time.time())) + \
        str(time.localtime(data.get("ended_at") or time.time()).tm_mday)
    show = _covered(data.get("show") or "", "Figtree.ttf")
    bits = [when, f"{len(players)} team{'s' if len(players) != 1 else ''}"]
    if show:
        bits.insert(0, show)
    draw.text((62, 392), "  ·  ".join(bits), font=_body(24, 500), fill=MUTED)
    draw.text((62, 432), "Live music trivia, played on every phone in the room.", font=_body(24, 500), fill=MUTED)

    # Right: the top five
    x0, y0, x1 = 668, 52, 1146
    rows = players[:5]
    row_h = 74
    y1 = y0 + 62 + row_h * len(rows) + 14
    draw.rounded_rectangle((x0, y0, x1, y1), radius=22, fill=STAGE, outline=RAIL, width=3)
    _spaced(draw, (x0 + 28, y0 + 24), "FINAL SCORES", _display(18), AMBER, 4)
    top_score = max(1, rows[0].get("score", 0))
    for i, p in enumerate(rows):
        ry = y0 + 62 + i * row_h
        bar_w = round((x1 - x0 - 40) * max(0, p.get("score", 0)) / top_score)
        draw.rounded_rectangle((x0 + 20, ry, x0 + 20 + max(bar_w, 24), ry + row_h - 12), radius=12,
                               fill=(64, 46, 52) if i == 0 else (44, 36, 86))
        cy = ry + (row_h - 12) / 2
        draw.text((x0 + 40, cy), f"{p.get('rank', i + 1)}.", font=_display(26), fill=AMBER if i == 0 else MUTED, anchor="lm")
        score = f"{p.get('score', 0):,}"
        fs = _display(26)
        sw = draw.textlength(score, font=fs)
        draw.text((x1 - 36, cy), score, font=fs, fill=TEXT, anchor="rm")
        name = _covered(p.get("name") or "", "Figtree.ttf") or "Team"
        fn = _body(28, 700)
        name = _clip(draw, name, fn, (x1 - 36 - sw - 24) - (x0 + 92))
        draw.text((x0 + 92, cy), name, font=fn, fill=TEXT, anchor="lm")

    _footer(img, draw)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88, optimize=True, progressive=True)
    return buf.getvalue()


def render_default():
    """The stand-in preview (no night's card): logo, a line about the show, the booking footer."""
    img = _background()
    draw = ImageDraw.Draw(img)
    logo = _logo(760)
    if logo:
        img.paste(logo, ((W - logo.width) // 2, 70), logo)
    f = _display(46)
    draw.text((W / 2, 330), "The music trivia game show", font=f, fill=TEXT, anchor="mm")
    draw.text((W / 2, 392), "that packs your slow nights.", font=f, fill=AMBER, anchor="mm")
    draw.text((W / 2, 466), "Live music trivia for bars, played on every phone in the room.", font=_body(28, 500),
              fill=MUTED, anchor="mm")
    _footer(img, draw)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88, optimize=True, progressive=True)
    return buf.getvalue()


if __name__ == "__main__":
    # python -m drivers.share_card [results/<session>.json]  -> share_card_test.jpg / share_default.jpg
    import sys
    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8") as fh:
            out = render(json.load(fh))
        name = "share_card_test.jpg"
    else:
        out = render_default()
        name = "share_default.jpg"
    with open(name, "wb") as fh:
        fh.write(out)
    print(name, len(out), "bytes")
