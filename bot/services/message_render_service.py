# bot/services/message_render_service.py
"""
Hall of Fame message-card renderer.

Renders an awarded Discord message as a polished "Golden Trophy" card (PNG):
rounded gold-framed panel, warm glow, round avatar with a gold ring, the
message content in a bubble, reaction pills and a vector star with the reaction
count.

Cross-platform fonts (no binaries committed to the repo):
  * Linux/Docker  : DejaVu Sans (text) + Noto Color Emoji (emoji), installed via
                    apt in the Dockerfile.
  * Windows (dev) : Segoe UI + Segoe UI Emoji.
  * Fallback      : Pillow's bundled bitmap font (never crashes).

The trophy/star is drawn as a vector so it looks identical everywhere. Color
emoji are rendered glyph-by-glyph and resized, which works for both scalable
(COLR, Segoe) and fixed-size bitmap (CBDT, Noto) emoji fonts.
"""
from __future__ import annotations

import io
import logging
import math
import os
from functools import lru_cache

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

# Defense-in-depth against decompression-bomb images fetched from the CDN.
Image.MAX_IMAGE_PIXELS = 24_000_000
_MAX_FETCH_BYTES = 8 * 1024 * 1024  # 8 MiB cap on remote avatar/emoji images

# --------------------------------------------------------------------------- #
# Fonts — discovered at runtime, Linux first, then Windows, then bundled.
# --------------------------------------------------------------------------- #
_TEXT_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
]
_BOLD_FONTS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
]
_EMOJI_FONTS = [
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
    r"C:\Windows\Fonts\seguiemj.ttf",
]

GOLD = (255, 196, 70)
GOLD_SOFT = (240, 206, 120)


def _first_existing(paths: list[str]) -> str | None:
    for p in paths:
        if os.path.isfile(p):
            return p
    return None


@lru_cache(maxsize=64)
def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    path = _first_existing(_BOLD_FONTS if bold else _TEXT_FONTS)
    if path:
        try:
            return ImageFont.truetype(path, size)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("font load failed (%s): %s", path, e)
    return ImageFont.load_default()


@lru_cache(maxsize=1)
def _emoji_path() -> str | None:
    return _first_existing(_EMOJI_FONTS)


@lru_cache(maxsize=1024)
def _render_emoji(ch: str, px: int) -> Image.Image | None:
    """Render a single emoji cluster to an RGBA image of height ~px.

    Tries the requested size first (works for scalable COLR fonts like Segoe);
    falls back to the font's native bitmap strikes (Noto Color Emoji = 109px)
    and resizes. Returns ``None`` if no emoji font is available.
    """
    path = _emoji_path()
    if not path:
        return None
    for strike in (px, 109, 136, 128, 120, 96, 72, 64):
        try:
            f = ImageFont.truetype(path, strike)
        except Exception:
            continue
        try:
            canvas = Image.new("RGBA", (strike * 2 + 8, strike * 2 + 8), (0, 0, 0, 0))
            ImageDraw.Draw(canvas).text((4, 4), ch, font=f, embedded_color=True)
            bbox = canvas.getbbox()
            if not bbox:
                return None
            glyph = canvas.crop(bbox)
            if glyph.height != px:
                ratio = px / glyph.height
                glyph = glyph.resize((max(1, round(glyph.width * ratio)), px), Image.LANCZOS)
            return glyph
        except Exception:
            continue
    return None


# --------------------------------------------------------------------------- #
# Network
# --------------------------------------------------------------------------- #
async def _fetch_bytes(url: str) -> bytes | None:
    """Fetch a remote image with a hard size cap and no redirects.

    URLs come from Discord CDN (avatar / custom-emoji assets), but we still cap
    the payload and disable redirects as defense-in-depth against oversized
    downloads on the shared host.
    """
    try:
        async with aiohttp.ClientSession() as s, s.get(
            url, timeout=aiohttp.ClientTimeout(total=8), allow_redirects=False
        ) as r:
            if r.status != 200:
                return None
            if (r.content_length or 0) > _MAX_FETCH_BYTES:
                return None
            data = await r.content.read(_MAX_FETCH_BYTES + 1)
            if len(data) > _MAX_FETCH_BYTES:
                logger.debug("fetch image too large, skipping: %s", url)
                return None
            return data
    except Exception as e:
        logger.debug(f"fetch image failed: {e}")
    return None


def _safe_open(data: bytes | None) -> Image.Image | None:
    """Decode remote image bytes defensively (force full decode so errors surface
    here). Returns None on any failure — malformed, unsupported, or oversized."""
    if not data:
        return None
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
        return im
    except Exception as e:
        logger.debug("image open failed: %s", e)
        return None


# --------------------------------------------------------------------------- #
# Drawing primitives
# --------------------------------------------------------------------------- #
def _diag_gradient(w: int, h: int, c1, c2) -> Image.Image:
    s = 64
    small = Image.new("RGB", (s, s))
    px = small.load()
    for y in range(s):
        for x in range(s):
            t = (x + y) / (2 * (s - 1))
            px[x, y] = tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))
    return small.resize((w, h), Image.BILINEAR)


def _radial_glow(radius: int, color, strength: float = 0.5) -> Image.Image:
    d = radius * 2
    a = Image.new("L", (d, d), 0)
    dr = ImageDraw.Draw(a)
    for r in range(radius, 0, -1):
        dr.ellipse(
            (radius - r, radius - r, radius + r, radius + r),
            fill=int(255 * strength * (1 - r / radius) ** 2),
        )
    glow = Image.new("RGBA", (d, d), (*color, 0))
    glow.putalpha(a)
    return glow


def _circle(im: Image.Image, size: int) -> Image.Image:
    im = im.convert("RGBA").resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    im.putalpha(mask)
    return im


def _placeholder_avatar(size: int, initial: str) -> Image.Image:
    av = _circle(_diag_gradient(size, size, (88, 101, 242), (235, 69, 158)), size)
    d = ImageDraw.Draw(av)
    f = _font(True, int(size * 0.45))
    bb = d.textbbox((0, 0), initial, font=f)
    d.text(
        ((size - (bb[2] - bb[0])) / 2 - bb[0], (size - (bb[3] - bb[1])) / 2 - bb[1]),
        initial,
        font=f,
        fill=(255, 255, 255),
    )
    return av


def _star_points(cx, cy, r_out, r_in, n=5, rot=-math.pi / 2):
    return [
        (
            cx + (r_out if i % 2 == 0 else r_in) * math.cos(rot + i * math.pi / n),
            cy + (r_out if i % 2 == 0 else r_in) * math.sin(rot + i * math.pi / n),
        )
        for i in range(n * 2)
    ]


def _draw_star(img: Image.Image, cx, cy, r, fill=GOLD):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).polygon(_star_points(cx, cy, r, r * 0.42), fill=fill)
    img.alpha_composite(layer)


# --------------------------------------------------------------------------- #
# Rich text (body font + color-emoji font)
# --------------------------------------------------------------------------- #
def _is_emoji(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2B00 <= cp <= 0x2BFF
        or 0x1F1E6 <= cp <= 0x1F1FF
        or cp in (0x2764, 0x2728, 0x203C, 0x2049, 0x20E3, 0x2122, 0x2139)
        or cp in (0x200D, 0xFE0F, 0xFE0E)
        or 0x1F3FB <= cp <= 0x1F3FF
    )


def _segments(text: str):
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


def _emoji_clusters(s: str):
    clusters, cur = [], ""
    for ch in s:
        cp = ord(ch)
        glue = (
            cp in (0x200D, 0xFE0F, 0xFE0E, 0x20E3)
            or 0x1F3FB <= cp <= 0x1F3FF
            or 0x1F1E6 <= cp <= 0x1F1FF
        )
        if not cur:
            cur = ch
        elif glue or (cur and ord(cur[-1]) == 0x200D):
            cur += ch
        else:
            clusters.append(cur)
            cur = ch
    if cur:
        clusters.append(cur)
    return clusters


def _rich_len(text, tf, px) -> float:
    w = 0.0
    for is_e, chunk in _segments(text):
        if is_e:
            for cl in _emoji_clusters(chunk):
                g = _render_emoji(cl, px)
                w += (g.width + 2) if g else px
        else:
            w += tf.getlength(chunk)
    return w


def _draw_rich(img, xy, text, tf, px, fill, baseline_pad=0):
    d = ImageDraw.Draw(img)
    x, y = xy
    for is_e, chunk in _segments(text):
        if is_e:
            for cl in _emoji_clusters(chunk):
                g = _render_emoji(cl, px)
                if g:
                    img.alpha_composite(g, (int(x), int(y + baseline_pad)))
                    x += g.width + 2
                else:
                    x += px
        else:
            d.text((x, y), chunk, font=tf, fill=fill)
            x += tf.getlength(chunk)
    return x


def _wrap_rich(text, tf, px, max_w):
    lines = []
    for para in (text or "").split("\n"):
        if not para.strip():
            lines.append("")
            continue
        line = ""
        for word in para.split(" "):
            cand = word if not line else line + " " + word
            if _rich_len(cand, tf, px) <= max_w:
                line = cand
            else:
                if line:
                    lines.append(line)
                line = word
        if line:
            lines.append(line)
    return lines


def _reaction_label(reaction: discord.Reaction) -> tuple[str, str | None]:
    """Return (unicode_str, custom_emoji_url). Exactly one is meaningful."""
    e = reaction.emoji
    if isinstance(e, str):
        return e, None
    url = getattr(e, "url", None)
    return "", (str(url) if url else None)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
async def render_message_card(message: discord.Message, *, stars: int | None = None) -> bytes:
    """Render the awarded message as a Golden-Trophy Hall of Fame card (PNG bytes).

    ``stars`` is the effective (deduplicated) reaction count computed by the cog;
    when omitted it falls back to the raw reaction sum on the message.
    """
    author = message.author
    name = author.display_name or "Někdo"
    content = message.content or ""
    if stars is None:
        stars = sum(r.count for r in message.reactions) if message.reactions else 0

    W = 1000
    pad = 40
    body_px = 30
    emoji_px = 30
    tf = _font(False, body_px)
    body = _wrap_rich(content, tf, emoji_px, W - 2 * pad - 44)[:14]

    ring = 110
    header_h = 150
    bubble_pad = 16
    line_h = 42
    bubble_h = max(line_h + 2 * bubble_pad, len(body) * line_h + 2 * bubble_pad) if body else 0
    footer_h = 90
    H = header_h + ring + 28 + (bubble_h + 22 if body else 0) + footer_h

    img = _diag_gradient(W, H, (28, 24, 16), (18, 16, 22)).convert("RGBA")
    img.alpha_composite(_radial_glow(360, (255, 180, 60), 0.45), (W // 2 - 360, -150))
    dr = ImageDraw.Draw(img)

    # Gold frame
    for i, col in enumerate([(120, 92, 30), (200, 158, 70), GOLD]):
        dr.rounded_rectangle((10 + i, 10 + i, W - 11 - i, H - 11 - i), radius=28, outline=col, width=2)

    # Title
    _draw_star(img, W // 2, 64, 30, fill=GOLD)
    title = "SÍŇ SLÁVY"
    tfu = _font(True, 40)
    dr.text(((W - tfu.getlength(title)) / 2, 92), title, font=tfu, fill=GOLD)

    # Avatar with gold ring
    ax, ay = pad + 8, header_h
    dr.ellipse((ax - 4, ay - 4, ax + ring + 4, ay + ring + 4), outline=GOLD, width=4)
    avatar_img = _safe_open(await _fetch_bytes(str(author.display_avatar.url)))
    av = (
        _circle(avatar_img, ring)
        if avatar_img
        else _placeholder_avatar(ring, (name[:1] or "?").upper())
    )
    img.alpha_composite(av, (ax, ay))

    # Name + meta
    nx = ax + ring + 28
    dr.text((nx, ay + 10), name, font=_font(True, 34), fill=(255, 255, 255))
    chan = getattr(message.channel, "name", None)
    meta = message.created_at.strftime("%d.%m.%Y %H:%M") + (f"  ·  #{chan}" if chan else "")
    dr.text((nx, ay + 54), meta, font=_font(False, 22), fill=(190, 175, 140))

    # Content bubble
    by = ay + ring + 28
    if body:
        dr.rounded_rectangle((pad, by, W - pad, by + bubble_h), radius=18, fill=(34, 30, 24, 235))
        y = by + bubble_pad
        for ln in body:
            _draw_rich(img, (pad + 22, y), ln, tf, emoji_px, (235, 228, 214))
            y += line_h
        by = by + bubble_h + 22

    # Footer: star + count + a few reaction pills
    sy = by + 18
    _draw_star(img, pad + 26, sy, 22, fill=GOLD)
    _draw_rich(
        img,
        (pad + 60, sy - 16),
        f"{stars} reakcí v síni slávy",
        _font(True, 30),
        30,
        GOLD_SOFT,
    )

    # reaction pills (top 4 by count) on the right
    px = W - pad
    pill_f = _font(False, 22)
    for reaction in sorted(message.reactions, key=lambda r: r.count, reverse=True)[:4]:
        uni, url = _reaction_label(reaction)
        count = str(reaction.count)
        cw = pill_f.getlength(count)
        if uni:
            clusters = _emoji_clusters(uni)
            g = _render_emoji(clusters[0] if clusters else uni, 24)
        else:
            cim = _safe_open(await _fetch_bytes(url)) if url else None
            g = _circle(cim, 24) if cim else None
        ew = (g.width if g else 0)
        w = 12 + ew + (8 if g else 0) + cw + 12
        x0 = px - w
        h = 40
        dr.rounded_rectangle((x0, sy - 20, x0 + w, sy - 20 + h), radius=h // 2,
                             fill=(45, 41, 30), outline=(90, 78, 48), width=2)
        cx = x0 + 12
        if g:
            img.alpha_composite(g, (int(cx), int(sy - 20 + (h - 24) / 2)))
            cx += ew + 8
        dr.text((cx, sy - 20 + (h - pill_f.size) / 2 - 2), count, font=pill_f, fill=(220, 221, 222))
        px = x0 - 10

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG")
    out.seek(0)
    return out.read()
