# bot/cogs/leveling_cog.py
#
# MEE6-style LEVELING cog. This cog is *read-only* with respect to XP: it never
# grants or mutates XP/points (that is economy_cog's job). It only reads the
# existing ``xp_stats`` table to render:
#
#   * /rank [user]        — a generated PIL rank card (avatar, level, XP bar, rank)
#   * /leaderboard [by]   — top-10 embed by xp or points
#   * /levels             — alias of /rank for the invoking user
#
# Prefix aliases !rank / !levels / !leaderboard are also provided.
#
# The leveling curve (xp <-> level) is reused from economy_queries so the level
# shown here always matches the one economy_cog persists.
from __future__ import annotations

import io
import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.economy_queries import level_to_xp, xp_to_level
from bot.database.queries.leveling_queries import (
    LevelingQueries,
    progress_pct,
    render_bar,
)

logger = logging.getLogger(__name__)

try:
    from PIL import Image, ImageDraw, ImageFont

    _PIL_OK = True
except Exception:  # pragma: no cover - Pillow is expected to be present
    _PIL_OK = False


# --------------------------------------------------------------------------- #
# Rank card rendering (PIL). Kept defensive: any failure falls back to text.
# --------------------------------------------------------------------------- #

CARD_W, CARD_H = 900, 270
_BG = (30, 33, 41)
_PANEL = (24, 26, 32)
_ACCENT = (88, 101, 242)  # discord blurple
_BAR_BG = (60, 63, 72)
_TEXT = (235, 237, 240)
_MUTED = (160, 165, 175)


def _font(size: int):
    """Best-effort font loader; falls back to PIL's bitmap default."""
    for name in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _circle_avatar(avatar_bytes: bytes | None, size: int) -> "Image.Image | None":
    if avatar_bytes is None:
        return None
    try:
        av = Image.open(io.BytesIO(avatar_bytes)).convert("RGBA").resize((size, size))
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
        av.putalpha(mask)
        return av
    except Exception:
        return None


def render_rank_card(
    *,
    username: str,
    avatar_bytes: bytes | None,
    level: int,
    xp: int,
    xp_floor: int,
    xp_next: int,
    rank: int | None,
    total: int,
) -> bytes:
    """Render a rank card PNG and return the raw bytes. Pure-ish (no I/O besides
    the in-memory avatar decode). Raises if PIL is unavailable."""
    if not _PIL_OK:
        raise RuntimeError("Pillow not available")

    img = Image.new("RGBA", (CARD_W, CARD_H), _BG)
    draw = ImageDraw.Draw(img)

    # inner panel
    draw.rounded_rectangle((20, 20, CARD_W - 20, CARD_H - 20), radius=24, fill=_PANEL)

    # avatar
    av_size = 160
    av_x, av_y = 50, (CARD_H - av_size) // 2
    avatar = _circle_avatar(avatar_bytes, av_size)
    # accent ring
    draw.ellipse(
        (av_x - 6, av_y - 6, av_x + av_size + 6, av_y + av_size + 6),
        outline=_ACCENT,
        width=6,
    )
    if avatar is not None:
        img.paste(avatar, (av_x, av_y), avatar)
    else:
        draw.ellipse((av_x, av_y, av_x + av_size, av_y + av_size), fill=_BAR_BG)

    text_x = av_x + av_size + 40
    f_name = _font(40)
    f_small = _font(24)
    f_big = _font(34)

    # username
    draw.text((text_x, 50), username[:24], font=f_name, fill=_TEXT)

    # rank / level line (right-aligned-ish info)
    rank_str = f"#{rank}" if rank else "—"
    info = f"RANK {rank_str}   •   LEVEL {level}"
    draw.text((text_x, 105), info, font=f_big, fill=_ACCENT)

    # progress bar geometry
    bar_x0, bar_y0 = text_x, 175
    bar_x1, bar_y1 = CARD_W - 60, 205
    pct = progress_pct(xp, xp_floor, xp_next)
    # bar background
    draw.rounded_rectangle((bar_x0, bar_y0, bar_x1, bar_y1), radius=14, fill=_BAR_BG)
    # bar fill
    fill_w = int((bar_x1 - bar_x0) * pct / 100)
    if fill_w > 0:
        draw.rounded_rectangle(
            (bar_x0, bar_y0, bar_x0 + max(fill_w, 28), bar_y1), radius=14, fill=_ACCENT
        )

    into = xp - xp_floor
    need = max(0, xp_next - xp_floor)
    draw.text(
        (bar_x0, bar_y1 + 12),
        f"{into} / {need} XP  ({pct}%)   •   celkem {xp} XP",
        font=f_small,
        fill=_MUTED,
    )

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


class LevelingCog(commands.Cog):
    """MEE6-style leveling: rank cards & leaderboards. Read-only on XP."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)

    async def cog_load(self):
        """Register the slash group on the guild and sync.

        No schema creation here — the ``xp_stats`` table is owned by economy_cog.
        """
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"Leveling group sync: {e}")

    # ----------------------------- helpers --------------------------------- #

    async def _build_rank_card(self, user: discord.abc.User | discord.Member) -> tuple[
        discord.File | None, str
    ]:
        """Return (file, fallback_text). file is None when DB/PIL unavailable —
        in which case fallback_text is a plain message describing the situation
        or the stats."""
        if database_service.pool is None:
            return None, "Databáze není dostupná, zkus to prosím později."

        st = await LevelingQueries.get_stats(database_service.pool, user.id)
        if not st:
            return None, f"{user.mention} zatím nemá žádná data. Napiš pár zpráv a vrať se. 🙂"

        xp = int(st["xp"])
        level = xp_to_level(xp)
        xp_floor = level_to_xp(level)
        xp_next = level_to_xp(level + 1)
        rank = await LevelingQueries.get_rank(database_service.pool, user.id, by="xp")
        total = await LevelingQueries.total_users(database_service.pool)

        # text fallback used when PIL fails
        pct = progress_pct(xp, xp_floor, xp_next)
        bar = render_bar(pct)
        fallback = (
            f"**{user.display_name}** — Level **{level}** "
            f"(rank #{rank or '—'}/{total})\n"
            f"`{bar}` {pct}%\n"
            f"{xp - xp_floor} / {max(0, xp_next - xp_floor)} XP do dalšího levelu "
            f"(celkem {xp} XP)"
        )

        if not _PIL_OK:
            return None, fallback

        # fetch avatar bytes (best-effort)
        avatar_bytes: bytes | None = None
        try:
            asset = user.display_avatar.with_size(256)
            avatar_bytes = await asset.read()
        except Exception:
            avatar_bytes = None

        try:
            png = render_rank_card(
                username=user.display_name,
                avatar_bytes=avatar_bytes,
                level=level,
                xp=xp,
                xp_floor=xp_floor,
                xp_next=xp_next,
                rank=rank,
                total=total,
            )
            return discord.File(io.BytesIO(png), filename="rank.png"), fallback
        except Exception as e:
            logger.warning(f"Rank card render failed, falling back to text: {e}")
            return None, fallback

    async def _build_leaderboard_embed(self, by: str) -> discord.Embed:
        by = "points" if by == "points" else "xp"
        rows = await LevelingQueries.leaderboard(database_service.pool, by=by, limit=10)
        title = "🏆 Žebříček — body" if by == "points" else "🏆 Žebříček — XP"
        embed = discord.Embed(title=title, color=discord.Color.blurple())
        if database_service.pool is None:
            embed.description = "Databáze není dostupná, zkus to prosím později."
            return embed
        if not rows:
            embed.description = "Zatím tu nikdo není. Buď první! 🙂"
            return embed

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = []
        for i, r in enumerate(rows, 1):
            prefix = medals.get(i, f"**{i}.**")
            value = r["points"] if by == "points" else r["xp"]
            label = "bodů" if by == "points" else "XP"
            lines.append(
                f"{prefix} <@{r['user_id']}> — **{value}** {label} "
                f"(Lvl {r['level']})"
            )
        embed.description = "\n".join(lines)
        return embed

    # ------------------------------ slash ---------------------------------- #

    group = app_commands.Group(name="level", description="Levely a žebříčky")

    @group.command(name="rank", description="Zobrazí tvoji (nebo cizí) rank kartu")
    @app_commands.describe(user="Uživatel (volitelné, výchozí ty)")
    async def rank(self, itx: Interaction, user: discord.Member | None = None):
        await itx.response.defer()
        target = user or itx.user
        file, fallback = await self._build_rank_card(target)
        if file is not None:
            await itx.followup.send(file=file)
        else:
            await itx.followup.send(fallback)

    @group.command(name="leaderboard", description="Top 10 podle XP nebo bodů")
    @app_commands.describe(by="xp nebo points")
    @app_commands.choices(
        by=[
            app_commands.Choice(name="XP", value="xp"),
            app_commands.Choice(name="Body", value="points"),
        ]
    )
    async def leaderboard(self, itx: Interaction, by: str = "xp"):
        await itx.response.defer()
        embed = await self._build_leaderboard_embed(by)
        await itx.followup.send(embed=embed)

    @group.command(name="me", description="Alias pro /level rank — tvoje karta")
    async def level_me(self, itx: Interaction):
        await self.rank.callback(self, itx, None)

    # ----------------------------- prefix ---------------------------------- #

    @commands.command(name="rank", aliases=["levels", "level"])
    async def rank_prefix(self, ctx: commands.Context, member: discord.Member | None = None):
        """!rank [@user] — rank karta (alias !levels)."""
        target = member or ctx.author
        file, fallback = await self._build_rank_card(target)
        if file is not None:
            await ctx.send(file=file)
        else:
            await ctx.send(fallback)

    @commands.command(name="leaderboard", aliases=["lb", "top"])
    async def leaderboard_prefix(self, ctx: commands.Context, by: str = "xp"):
        """!leaderboard [xp|points] — top 10."""
        embed = await self._build_leaderboard_embed(by)
        await ctx.send(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(LevelingCog(bot))
