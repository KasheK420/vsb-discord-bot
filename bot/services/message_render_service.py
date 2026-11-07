# bot/services/message_render_service.py
"""
Hall of Fame message-card renderer.

Renders an awarded Discord message as a clean "Discord-faithful" card (PNG):
a thin gold "HALL OF FAME" ribbon on top, then the message rendered like a real
Discord post — round avatar, name + timestamp, the content with full color
emoji (Unicode AND custom server emoji), and the reaction bar as pills.

Cross-platform fonts (no binaries committed to the repo):
  * Linux/Docker  : DejaVu Sans (text) + Noto Color Emoji (Unicode emoji),
                    installed via apt in the Dockerfile.
  * Windows (dev) : Segoe UI + Segoe UI Emoji.
  * Fallback      : Pillow's bundled bitmap font (never crashes).

Custom server emoji (``<:name:id>`` / ``<a:name:id>``) are not Unicode; they are
fetched from the Discord CDN and drawn inline. Unicode emoji are rendered
glyph-by-glyph and resized, which works for both scalable (COLR, Segoe) and
fixed-size bitmap (CBDT, Noto) emoji fonts. The HoF star is drawn as a vector.
"""

from __future__ import annotations

import asyncio
import io
import logging
import math
import os
import re
from functools import lru_cache

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)

# Defense-in-depth against decompression-bomb images fetched from the CDN.
Image.MAX_IMAGE_PIXELS = 24_000_000
_MAX_FETCH_BYTES = 8 * 1024 * 1024  # 8 MiB cap on remote avatar/emoji images

# Custom Discord emoji in message content: <:name:id> or <a:name:id> (animated).
_CUSTOM_EMOJI_RE = re.compile(r"<(a?):(\w+):(\d+)>")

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
DISCORD_BG = (49, 51, 56)
RIBBON_BG = (38, 32, 18)
PILL_BG = (43, 45, 49)
PILL_BD = (60, 63, 70)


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
    """Render a single Unicode emoji cluster to an RGBA image of height ~px.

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
async def _fetch_bytes(session: aiohttp.ClientSession, url: str) -> bytes | None:
    """Fetch a remote image with a hard size cap and no redirects.

    URLs come from Discord CDN (avatar / custom-emoji assets), but we still cap
    the payload and disable redirects as defense-in-depth against oversized
    downloads on the shared host.
    """
    try:
        async with session.get(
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


async def _prefetch_custom_emoji(session: aiohttp.ClientSession, content: str) -> dict[str, bytes]:
    """Download every custom emoji referenced in ``content`` once.

    Returns ``{emoji_id: raw bytes}``; failed downloads are simply absent (the
    drawer then falls back to ``:name:``). Decoding happens in the render thread.
    """
    raw: dict[str, bytes] = {}
    for animated, _name, eid in {m.groups() for m in _CUSTOM_EMOJI_RE.finditer(content)}:
        ext = "gif" if animated else "png"
        data = await _fetch_bytes(session, f"https://cdn.discordapp.com/emojis/{eid}.{ext}")
        if data is None and animated:  # animated fetch failed → try static frame
            data = await _fetch_bytes(session, f"https://cdn.discordapp.com/emojis/{eid}.png")
        if data is not None:
            raw[eid] = data
    return raw


def _decode_custom_emoji(raw: dict[str, bytes], px: int) -> dict[str, Image.Image]:
    """``{emoji_id: RGBA image}`` sized to ~px; undecodable emoji are dropped."""
    cache: dict[str, Image.Image] = {}
    for eid, data in raw.items():
        img = _safe_open(data)
        if img is None:
            continue
        img = img.convert("RGBA")
        if img.height != px:
            ratio = px / img.height
            img = img.resize((max(1, round(img.width * ratio)), px), Image.LANCZOS)
        cache[eid] = img
    return cache


# --------------------------------------------------------------------------- #
# Drawing primitives
# --------------------------------------------------------------------------- #
def _circle(im: Image.Image, size: int) -> Image.Image:
    im = im.convert("RGBA").resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    im.putalpha(mask)
    return im


def _diag_gradient(w: int, h: int, c1, c2) -> Image.Image:
    s = 64
    small = Image.new("RGB", (s, s))
    px = small.load()
    for y in range(s):
        for x in range(s):
            t = (x + y) / (2 * (s - 1))
            px[x, y] = tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3))
    return small.resize((w, h), Image.BILINEAR)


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
# Rich text: text + Unicode emoji font + custom Discord emoji images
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


def _tokenize(text: str):
    """Split text into rich tokens: ('txt', s) | ('uemoji', cluster) | ('cemoji', id).

    Custom emoji tokens (``<:name:id>``) become ('cemoji', id); everything else
    is sub-split into plain text and Unicode-emoji runs.
    """
    tokens: list[tuple[str, str]] = []

    def _add_plain(seg: str):
        for ch in seg:
            if _is_emoji(ch):
                if tokens and tokens[-1][0] == "uemoji":
                    tokens[-1] = ("uemoji", tokens[-1][1] + ch)
                else:
                    tokens.append(("uemoji", ch))
            else:
                if tokens and tokens[-1][0] == "txt":
                    tokens[-1] = ("txt", tokens[-1][1] + ch)
                else:
                    tokens.append(("txt", ch))

    pos = 0
    for m in _CUSTOM_EMOJI_RE.finditer(text):
        if m.start() > pos:
            _add_plain(text[pos : m.start()])
        tokens.append(("cemoji", m.group(3)))
        pos = m.end()
    if pos < len(text):
        _add_plain(text[pos:])
    return tokens


def _token_width(tok, tf, px, cemoji) -> float:
    kind, val = tok
    if kind == "txt":
        return tf.getlength(val)
    if kind == "uemoji":
        w = 0.0
        for cl in _emoji_clusters(val):
            g = _render_emoji(cl, px)
            w += (g.width + 2) if g else px
        return w
    # cemoji
    img = cemoji.get(val)
    return (img.width + 2) if img is not None else tf.getlength(":?:")


def _wrap_tokens(tokens, tf, px, max_w, cemoji):
    """Greedy word-wrap over rich tokens. Returns a list of lines (token lists)."""
    lines, line, line_w = [], [], 0.0

    def flush():
        nonlocal line, line_w
        lines.append(line)
        line, line_w = [], 0.0

    space_w = tf.getlength(" ")
    for kind, val in tokens:
        if kind == "txt":
            parts = val.split(" ")
            for i, word in enumerate(parts):
                if i > 0 and line:  # re-insert the space that was the split point
                    line.append(("txt", " "))
                    line_w += space_w
                if not word:
                    continue
                w = tf.getlength(word)
                if line and line_w + w > max_w:
                    flush()
                line.append(("txt", word))
                line_w += w
        else:
            w = _token_width((kind, val), tf, px, cemoji)
            if line and line_w + w > max_w:
                flush()
            line.append((kind, val))
            line_w += w
    if line:
        flush()
    return lines


def _line_width(line, tf, px, cemoji) -> float:
    return sum(_token_width(t, tf, px, cemoji) for t in line)


def _draw_line(img, xy, line, tf, px, fill, cemoji):
    d = ImageDraw.Draw(img)
    x, y = xy
    for kind, val in line:
        if kind == "txt":
            d.text((x, y), val, font=tf, fill=fill)
            x += tf.getlength(val)
        elif kind == "uemoji":
            for cl in _emoji_clusters(val):
                g = _render_emoji(cl, px)
                if g:
                    img.alpha_composite(g, (int(x), int(y)))
                    x += g.width + 2
                else:
                    x += px
        else:  # cemoji
            g = cemoji.get(val)
            if g is not None:
                img.alpha_composite(g, (int(x), int(y)))
                x += g.width + 2
            else:
                d.text((x, y), ":?:", font=tf, fill=fill)
                x += tf.getlength(":?:")
    return x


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
    """Render the awarded message as a Discord-faithful Hall of Fame card (PNG bytes).

    ``stars`` is the effective (deduplicated) reaction count computed by the cog;
    when omitted it falls back to the raw reaction sum on the message.
    """
    author = message.author
    name = author.display_name or "Někdo"
    content = message.content or ""
    if stars is None:
        stars = sum(r.count for r in message.reactions) if message.reactions else 0
    chan = getattr(message.channel, "name", None)
    meta = message.created_at.strftime("%d.%m.%Y %H:%M") + (f"  ·  #{chan}" if chan else "")
    has_reactions = bool(message.reactions)
    pills: list[tuple[str, str | None, int]] = []
    for reaction in sorted(message.reactions, key=lambda r: r.count, reverse=True)[:6]:
        uni, url = _reaction_label(reaction)
        pills.append((uni, url, reaction.count))

    async with aiohttp.ClientSession() as session:
        emoji_raw = await _prefetch_custom_emoji(session, content)
        avatar_raw = await _fetch_bytes(session, str(author.display_avatar.url))
        pill_raw: dict[str, bytes] = {}
        for uni, url, _count in pills:
            if not uni and url and url not in pill_raw:
                data = await _fetch_bytes(session, url)
                if data is not None:
                    pill_raw[url] = data

    # Pillow drawing is CPU-bound; keep it off the event loop.
    return await asyncio.to_thread(
        _draw_message_card,
        name=name,
        content=content,
        stars=stars,
        meta=meta,
        has_reactions=has_reactions,
        pills=pills,
        emoji_raw=emoji_raw,
        avatar_raw=avatar_raw,
        pill_raw=pill_raw,
    )


def _draw_message_card(
    *,
    name: str,
    content: str,
    stars: int,
    meta: str,
    has_reactions: bool,
    pills: list[tuple[str, str | None, int]],
    emoji_raw: dict[str, bytes],
    avatar_raw: bytes | None,
    pill_raw: dict[str, bytes],
) -> bytes:
    W = 1000
    left = 28
    body_px = 30
    line_h = 42
    tf = _font(False, body_px)
    name_f = _font(True, 30)
    small_f = _font(False, 23)

    cemoji = _decode_custom_emoji(emoji_raw, body_px)
    avatar_x = left
    text_x = left + 80 + 22  # avatar(80) + gap
    body = _wrap_tokens(_tokenize(content), tf, body_px, W - text_x - 24, cemoji)[:14]

    ribbon_h = 60
    content_top = ribbon_h + 100  # below avatar's name + timestamp rows
    content_block = len(body) * line_h
    pills_h = 48 if has_reactions else 0
    H = max(content_top + content_block, ribbon_h + 16 + 80) + pills_h + 28

    img = Image.new("RGBA", (W, H), (*DISCORD_BG, 255))
    dr = ImageDraw.Draw(img)

    # Top gold "HALL OF FAME" ribbon
    dr.rectangle((0, 0, W, ribbon_h), fill=RIBBON_BG)
    dr.line((0, ribbon_h, W, ribbon_h), fill=GOLD, width=2)
    _draw_star(img, 34, ribbon_h // 2, 16, fill=GOLD)
    dr.text((60, 15), "HALL OF FAME", font=_font(True, 26), fill=GOLD)
    badge = f"{stars}"
    bw = _font(True, 26).getlength(badge)
    dr.text((W - 30 - 22 - bw, 15), badge, font=_font(True, 26), fill=GOLD_SOFT)
    _draw_star(img, W - 28, ribbon_h // 2, 14, fill=GOLD)

    # Avatar (round, gold ring)
    ay = ribbon_h + 26
    dr.ellipse((avatar_x - 3, ay - 3, avatar_x + 80 + 3, ay + 80 + 3), outline=GOLD, width=3)
    avatar_img = _safe_open(avatar_raw)
    av = (
        _circle(avatar_img, 80)
        if avatar_img
        else _placeholder_avatar(80, (name[:1] or "?").upper())
    )
    img.alpha_composite(av, (avatar_x, ay))

    # Name + timestamp/channel
    dr.text((text_x, ay), name, font=name_f, fill=(255, 255, 255))
    dr.text((text_x, ay + 40), meta, font=small_f, fill=(150, 152, 157))

    # Content
    y = content_top
    for line in body:
        _draw_line(img, (text_x, y), line, tf, body_px, (219, 222, 225), cemoji)
        y += line_h

    # Reaction pills
    if has_reactions:
        py = max(y + 6, ay + 92)
        px = text_x
        pill_f = _font(False, 22)
        for i, (uni, url, reaction_count) in enumerate(pills):
            count = str(reaction_count)
            if uni:
                cl = _emoji_clusters(uni)
                g = _render_emoji(cl[0] if cl else uni, 24)
            else:
                cim = _safe_open(pill_raw.get(url)) if url else None
                g = _circle(cim, 24) if cim else None
            ew = g.width if g else 0
            cw = pill_f.getlength(count)
            w = 12 + ew + (8 if g else 0) + cw + 12
            highlight = i == 0
            dr.rounded_rectangle(
                (px, py, px + w, py + 40),
                radius=20,
                fill=(60, 52, 28) if highlight else PILL_BG,
                outline=GOLD if highlight else PILL_BD,
                width=2,
            )
            cx = px + 12
            if g:
                img.alpha_composite(g, (int(cx), int(py + 8)))
                cx += ew + 8
            dr.text((cx, py + (40 - pill_f.size) / 2 - 2), count, font=pill_f, fill=(220, 221, 222))
            px += w + 10

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG")
    out.seek(0)
    return out.read()
