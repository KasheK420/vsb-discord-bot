"""
scripts/hof_preview.py — DEV-ONLY Hall of Fame card preview generator.

Renders several visual *style variants* of the Hall of Fame card with mock data
(round avatar, Czech text with diacritics + emoji, reactions, stars) so we can
pick a direction before wiring it into bot/services/message_render_service.py.

Run:  python scripts/hof_preview.py
Out:  ./_hof_previews/hof_<style>.png

Local previews use Segoe UI + Segoe UI Emoji (Windows). Production uses the same
drawing helpers but with DejaVu Sans + Noto Color Emoji bundled via the Docker
image (see Dockerfile). The trophy/star glyph is drawn as a vector so it looks
identical on every platform.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

# --------------------------------------------------------------------------- #
# Fonts (local preview = Segoe; production loader lives in the real service)
# --------------------------------------------------------------------------- #
_WIN = r"C:\Windows\Fonts"


def _ft(candidates: list[str], size: int) -> ImageFont.FreeTypeFont:
    for name in candidates:
        p = name if os.path.isabs(name) else os.path.join(_WIN, name)
        if os.path.isfile(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def fonts(size: int, *, bold=False, light=False) -> ImageFont.FreeTypeFont:
    if bold:
        return _ft(["segoeuib.ttf", "arialbd.ttf"], size)
    if light:
        return _ft(["segoeuil.ttf", "segoeui.ttf", "arial.ttf"], size)
    return _ft(["segoeui.ttf", "arial.ttf"], size)


def emoji_font(size: int) -> ImageFont.FreeTypeFont:
    # Segoe color emoji renders best at multiples of ~109; PIL scales anyway.
    return _ft(["seguiemj.ttf"], size)


# --------------------------------------------------------------------------- #
# Drawing helpers (these graduate into the production service)
# --------------------------------------------------------------------------- #
def diag_gradient(w: int, h: int, c1, c2) -> Image.Image:
    """Smooth diagonal two-color gradient (small render + upscale = fast)."""
    s = 64
    small = Image.new("RGB", (s, s))
    px = small.load()
    for y in range(s):
        for x in range(s):
            t = (x + y) / (2 * (s - 1))
            px[x, y] = tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))
    return small.resize((w, h), Image.BILINEAR)


def vgrad(w: int, h: int, c1, c2) -> Image.Image:
    img = Image.new("RGB", (w, h), c1)
    dr = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(1, h - 1)
        dr.line([(0, y), (w, y)], fill=tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3)))
    return img


def radial_glow(radius: int, color, strength: float = 1.0) -> Image.Image:
    """RGBA soft radial glow, transparent at the edges."""
    d = radius * 2
    a = Image.new("L", (d, d), 0)
    dr = ImageDraw.Draw(a)
    for r in range(radius, 0, -1):
        alpha = int(255 * strength * (1 - r / radius) ** 2)
        dr.ellipse((radius - r, radius - r, radius + r, radius + r), fill=alpha)
    glow = Image.new("RGBA", (d, d), (*color, 0))
    glow.putalpha(a)
    return glow


def circle_avatar(im: Image.Image, size: int) -> Image.Image:
    im = im.convert("RGBA").resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    im.putalpha(mask)
    return im


def placeholder_avatar(size: int, initial: str, c1, c2) -> Image.Image:
    base = diag_gradient(size, size, c1, c2)
    av = circle_avatar(base, size)
    d = ImageDraw.Draw(av)
    f = fonts(int(size * 0.45), bold=True)
    bb = d.textbbox((0, 0), initial, font=f)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    d.text(
        ((size - tw) / 2 - bb[0], (size - th) / 2 - bb[1]), initial, font=f, fill=(255, 255, 255)
    )
    return av


def star_points(cx, cy, r_out, r_in, n=5, rot=-math.pi / 2):
    pts = []
    for i in range(n * 2):
        ang = rot + i * math.pi / n
        r = r_out if i % 2 == 0 else r_in
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return pts


def draw_star(img: Image.Image, cx, cy, r, fill=(255, 196, 70), outline=None):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    d.polygon(star_points(cx, cy, r, r * 0.42), fill=fill, outline=outline, width=max(1, r // 16))
    img.alpha_composite(layer)


def rounded_panel(size, radius, fill, *, shadow=True, shadow_color=(0, 0, 0, 140)):
    """Return an RGBA panel with rounded corners and an optional drop shadow."""
    w, h = size
    pad = 24 if shadow else 0
    canvas = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
    if shadow:
        sh = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(sh).rounded_rectangle(
            (pad, pad + 6, pad + w, pad + h + 6), radius=radius, fill=shadow_color
        )
        canvas.alpha_composite(sh.filter(ImageFilter.GaussianBlur(12)))
    panel = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(panel).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=fill)
    canvas.alpha_composite(panel, (pad, pad))
    return canvas, pad


# --- rich text: mix body font with color-emoji font -------------------------
def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2B00 <= cp <= 0x2BFF
        or 0x1F1E6 <= cp <= 0x1F1FF
        or cp in (0x2764, 0x2728, 0x203C, 0x2049)
        or cp in (0x200D, 0xFE0F, 0x20E3)
        or 0x1F3FB <= cp <= 0x1F3FF
    )


def _segments(text: str):
    """Yield (is_emoji, chunk) runs, gluing emoji modifiers/ZWJ together."""
    out, cur, cur_e = [], "", None
    for ch in text:
        e = _is_emoji(ch)
        if cur and e == cur_e:
            cur += ch
        else:
            if cur:
                out.append((cur_e, cur))
            cur, cur_e = ch, e
    if cur:
        out.append((cur_e, cur))
    return out


def rich_len(text, tf, ef):
    w = 0
    for is_e, chunk in _segments(text):
        w += (ef if is_e else tf).getlength(chunk)
    return w


def draw_rich(img, xy, text, tf, ef, fill):
    d = ImageDraw.Draw(img)
    x, y = xy
    for is_e, chunk in _segments(text):
        if is_e:
            d.text((x, y), chunk, font=ef, embedded_color=True)
            x += ef.getlength(chunk)
        else:
            d.text((x, y), chunk, font=tf, fill=fill)
            x += tf.getlength(chunk)
    return x


def wrap_rich(text, tf, ef, max_w):
    lines, line = [], ""
    for word in text.split(" "):
        cand = word if not line else line + " " + word
        if rich_len(cand, tf, ef) <= max_w:
            line = cand
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def reaction_pill(draw_img, x, y, emoji, count, tf, ef, *, h=40, highlight=False):
    pad = 14
    ew = ef.getlength(emoji)
    cw = tf.getlength(str(count))
    w = pad + ew + 8 + cw + pad
    d = ImageDraw.Draw(draw_img)
    bg = (60, 52, 28) if highlight else (45, 47, 53)
    bd = (240, 196, 80) if highlight else (60, 63, 70)
    d.rounded_rectangle((x, y, x + w, y + h), radius=h // 2, fill=bg, outline=bd, width=2)
    draw_img_alpha = draw_img
    d2 = ImageDraw.Draw(draw_img_alpha)
    ey = y + (h - ef.size) / 2 - 2
    d2.text((x + pad, ey), emoji, font=ef, embedded_color=True)
    ty = y + (h - tf.size) / 2 - 2
    d2.text((x + pad + ew + 8, ty), str(count), font=tf, fill=(220, 221, 222))
    return w


# --------------------------------------------------------------------------- #
# Mock data
# --------------------------------------------------------------------------- #
DATA = {
    "author": "Jan Novák",
    "initial": "J",
    "av_c1": (88, 101, 242),  # blurple
    "av_c2": (235, 69, 158),  # pink
    "content": "ngl tohle je úplně nejlepší hláška co tu kdy padla 😂 přihlašte mě do síně slávy hned teď ⭐🔥",
    "channel": "#general",
    "when": "dnes v 14:32",
    "reactions": [("⭐", 23), ("😂", 15), ("🔥", 8)],
    "stars": 23,
}

GOLD = (255, 196, 70)
GOLD_SOFT = (240, 206, 120)
DISCORD_BG = (49, 51, 56)
DISCORD_PANEL = (43, 45, 49)


# --------------------------------------------------------------------------- #
# Variant A — Discord Faithful
# --------------------------------------------------------------------------- #
def variant_discord(d=DATA) -> Image.Image:
    W = 1000
    tf = fonts(30)
    name_f = fonts(30, bold=True)
    small = fonts(23)
    ef = emoji_font(30)
    ef_small = emoji_font(26)

    body = wrap_rich(d["content"], tf, ef, W - 200)
    H = 150 + len(body) * 42 + 70
    img = Image.new("RGBA", (W, H), (*DISCORD_BG, 255))
    dr = ImageDraw.Draw(img)

    # top gold ribbon
    dr.rounded_rectangle((0, 0, W, 60), radius=0, fill=(36, 30, 16))
    draw_star(img, 34, 30, 16, fill=GOLD)
    dr.text((60, 16), "HALL OF FAME", font=fonts(26, bold=True), fill=GOLD)
    badge = f"{d['stars']} ⭐"
    bw = rich_len(badge, fonts(26, bold=True), ef)
    draw_rich(img, (W - bw - 24, 16), badge, fonts(26, bold=True), ef, GOLD_SOFT)

    # avatar + message
    av = placeholder_avatar(80, d["initial"], d["av_c1"], d["av_c2"])
    img.alpha_composite(av, (28, 84))
    nx = 130
    dr.text((nx, 86), d["author"], font=name_f, fill=(255, 255, 255))
    namew = name_f.getlength(d["author"])
    dr.text((nx + namew + 14, 94), d["when"], font=small, fill=(150, 152, 157))

    y = 128
    for ln in body:
        draw_rich(img, (nx, y), ln, tf, ef, (219, 222, 225))
        y += 42

    y += 8
    x = nx
    for i, (em, ct) in enumerate(d["reactions"]):
        x += reaction_pill(img, x, y, em, ct, small, ef_small, highlight=(i == 0)) + 10

    return img.convert("RGB")


# --------------------------------------------------------------------------- #
# Variant B — Golden Trophy
# --------------------------------------------------------------------------- #
def variant_golden(d=DATA) -> Image.Image:
    W = 1000
    tf = fonts(30)
    ef = emoji_font(30)
    ef_small = emoji_font(26)
    small = fonts(23)

    body = wrap_rich(d["content"], tf, ef, W - 260)
    H = 250 + len(body) * 42 + 110

    img = diag_gradient(W, H, (28, 24, 16), (18, 16, 22)).convert("RGBA")
    # central warm glow
    glow = radial_glow(360, (255, 180, 60), strength=0.5)
    img.alpha_composite(glow, (W // 2 - 360, -150))

    # gold frame
    dr = ImageDraw.Draw(img)
    for i, col in enumerate([(120, 92, 30), (200, 158, 70), GOLD]):
        dr.rounded_rectangle(
            (10 + i, 10 + i, W - 11 - i, H - 11 - i), radius=28, outline=col, width=2
        )

    # trophy + title
    draw_star(img, W // 2, 70, 30, fill=GOLD)
    title = "SÍŇ SLÁVY"
    tfu = fonts(40, bold=True)
    tw = tfu.getlength(title)
    dr.text(((W - tw) / 2, 100), title, font=tfu, fill=GOLD)

    # avatar with gold ring
    ring = 110
    cx = 70 + ring // 2
    cy = 175 + ring // 2
    dr.ellipse((70 - 4, 175 - 4, 70 + ring + 4, 175 + ring + 4), outline=GOLD, width=4)
    av = placeholder_avatar(ring, d["initial"], d["av_c1"], d["av_c2"])
    img.alpha_composite(av, (70, 175))

    nx = 70 + ring + 28
    dr.text((nx, 182), d["author"], font=fonts(34, bold=True), fill=(255, 255, 255))
    dr.text((nx, 226), d["when"] + "  ·  " + d["channel"], font=small, fill=(190, 175, 140))

    # content bubble
    by = 175 + ring + 28
    bub_h = len(body) * 42 + 28
    dr.rounded_rectangle((40, by, W - 40, by + bub_h), radius=18, fill=(34, 30, 24, 230))
    y = by + 14
    for ln in body:
        draw_rich(img, (62, y), ln, tf, ef, (235, 228, 214))
        y += 42

    # big star badge
    by2 = by + bub_h + 22
    draw_star(img, 64, by2 + 20, 20, fill=GOLD)
    draw_rich(
        img, (92, by2 + 2), f"{d['stars']} reakcí v síni slávy", fonts(30, bold=True), ef, GOLD_SOFT
    )

    return img.convert("RGB")


# --------------------------------------------------------------------------- #
# Variant C — Clean Card
# --------------------------------------------------------------------------- #
def variant_clean(d=DATA) -> Image.Image:
    W = 1000
    tf = fonts(30)
    ef = emoji_font(30)
    ef_small = emoji_font(26)
    small = fonts(23)

    body = wrap_rich(d["content"], tf, ef, W - 220)
    inner_h = 150 + len(body) * 42 + 70
    bg = diag_gradient(W, inner_h + 80, (30, 32, 48), (42, 33, 64)).convert("RGBA")

    panel, pad = rounded_panel((W - 80, inner_h), 26, (*DISCORD_PANEL, 255))
    px, py = 40 - pad, 40 - pad
    bg.alpha_composite(panel, (px, py))
    img = bg
    dr = ImageDraw.Draw(img)

    ox, oy = 40, 40  # panel origin
    # star badge top-right
    draw_star(img, W - 40 - 36, oy + 36, 20, fill=GOLD)
    bw = fonts(26, bold=True).getlength(str(d["stars"]))
    dr.text(
        (W - 40 - 36 - 14 - bw, oy + 22), str(d["stars"]), font=fonts(26, bold=True), fill=GOLD_SOFT
    )

    av = placeholder_avatar(72, d["initial"], d["av_c1"], d["av_c2"])
    img.alpha_composite(av, (ox + 28, oy + 28))
    nx = ox + 28 + 72 + 22
    dr.text((nx, oy + 30), d["author"], font=fonts(30, bold=True), fill=(240, 241, 243))
    dr.text((nx, oy + 70), d["when"] + "  ·  " + d["channel"], font=small, fill=(148, 150, 158))

    y = oy + 124
    for ln in body:
        draw_rich(img, (ox + 28, y), ln, tf, ef, (213, 216, 222))
        y += 42

    y += 6
    x = ox + 28
    for i, (em, ct) in enumerate(d["reactions"]):
        x += reaction_pill(img, x, y, em, ct, small, ef_small, highlight=(i == 0)) + 10

    return img.convert("RGB")


# --------------------------------------------------------------------------- #
# Variant D — Spotlight
# --------------------------------------------------------------------------- #
def variant_spotlight(d=DATA) -> Image.Image:
    W = 1000
    tf = fonts(29)
    ef = emoji_font(29)
    small = fonts(23)

    body = wrap_rich(d["content"], tf, ef, W - 280)
    H = 430 + len(body) * 40
    img = vgrad(W, H, (16, 17, 23), (10, 10, 14)).convert("RGBA")

    # glow behind avatar
    glow = radial_glow(260, (255, 176, 64), strength=0.6)
    img.alpha_composite(glow, (W // 2 - 260, 30 - 60))

    # avatar centered with ring
    ring = 132
    ax = (W - ring) // 2
    ay = 60
    dr = ImageDraw.Draw(img)
    dr.ellipse((ax - 5, ay - 5, ax + ring + 5, ay + ring + 5), outline=GOLD, width=4)
    av = placeholder_avatar(ring, d["initial"], d["av_c1"], d["av_c2"])
    img.alpha_composite(av, (ax, ay))

    # name centered
    nf = fonts(40, bold=True)
    nw = nf.getlength(d["author"])
    dr.text(((W - nw) / 2, ay + ring + 18), d["author"], font=nf, fill=(255, 255, 255))

    # big star count
    cy = ay + ring + 90
    count = str(d["stars"])
    cf = fonts(64, bold=True)
    cw = cf.getlength(count)
    total_w = 56 + 18 + cw
    sx = (W - total_w) / 2
    draw_star(img, sx + 28, cy + 34, 28, fill=GOLD)
    dr.text((sx + 56 + 18, cy), count, font=cf, fill=GOLD)
    lf = fonts(22)
    lab = "reakcí · Síň slávy"
    dr.text(((W - lf.getlength(lab)) / 2, cy + 78), lab, font=lf, fill=(180, 165, 135))

    # content centered bubble
    by = cy + 120
    y = by
    for ln in body:
        lw = rich_len(ln, tf, ef)
        draw_rich(img, ((W - lw) / 2, y), ln, tf, ef, (210, 212, 218))
        y += 40

    return img.convert("RGB")


def main():
    out = Path(__file__).resolve().parent.parent / "_hof_previews"
    out.mkdir(exist_ok=True)
    variants = {
        "A_discord_faithful": variant_discord,
        "B_golden_trophy": variant_golden,
        "C_clean_card": variant_clean,
        "D_spotlight": variant_spotlight,
    }
    for name, fn in variants.items():
        p = out / f"hof_{name}.png"
        fn().save(p)
        print("wrote", p)


if __name__ == "__main__":
    main()
