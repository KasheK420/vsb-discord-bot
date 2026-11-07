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

import asyncio
import io
import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.economy_queries import level_to_xp, xp_to_level
from bot.database.queries.leveling_queries import LevelingQueries, progress_pct, render_bar

logger = logging.getLogger(__name__)

# Unified embed palette (a convention shared across cogs).
CLR_BRAND = 0x1ABC9C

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


def _circle_avatar(avatar_bytes: bytes | None, size: int) -> Image.Image | None:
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

    into = max(0, xp - xp_floor)
    need = max(0, xp_next - xp_floor)
    remaining = max(0, xp_next - xp)
    caption = f"{into} / {need} XP  ({pct}%)   •   do dalšího levelu zbývá {remaining} XP"
    draw.text((bar_x0, bar_y1 + 12), caption, font=f_small, fill=_MUTED)

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


class LeaderboardView(discord.ui.View):
    """Paging buttons for the leaderboard embed.

    Only the invoker may flip pages (keeps a shared channel button from being
    hijacked). Buttons auto-disable at the first/last page and the whole view
    times out after a few minutes.
    """

    def __init__(self, cog: LevelingCog, *, by: str, page: int, page_count: int, owner_id: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.by = by
        self.page = page
        self.page_count = page_count
        self.owner_id = owner_id
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_page.disabled = self.page <= 0
        self.next_page.disabled = self.page >= self.page_count - 1

    async def interaction_check(self, itx: Interaction) -> bool:
        if itx.user.id != self.owner_id:
            await itx.response.send_message(
                "Tlačítka může používat jen ten, kdo žebříček vyvolal. 🙂", ephemeral=True
            )
            return False
        return True

    async def _render(self, itx: Interaction) -> None:
        embed, self.page, self.page_count = await self.cog._build_leaderboard_embed(
            self.by, page=self.page, highlight_user_id=self.owner_id
        )
        self._sync_buttons()
        await itx.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_page(self, itx: Interaction, _btn: discord.ui.Button):
        self.page -= 1
        await self._render(itx)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_page(self, itx: Interaction, _btn: discord.ui.Button):
        self.page += 1
        await self._render(itx)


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

    async def _build_rank_card(
        self, user: discord.abc.User | discord.Member
    ) -> tuple[discord.File | None, str]:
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
        into = max(0, xp - xp_floor)
        need = max(0, xp_next - xp_floor)
        remaining = max(0, xp_next - xp)
        fallback = (
            f"**{user.display_name}** — Level **{level}** "
            f"(pořadí #{rank or '—'}/{total})\n"
            f"`{bar}` {pct}%\n"
            f"{into} / {need} XP • do dalšího levelu zbývá **{remaining}** XP "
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
            png = await asyncio.to_thread(
                render_rank_card,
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

    async def _build_leaderboard_embed(
        self, by: str, *, page: int = 0, highlight_user_id: int | None = None
    ) -> tuple[discord.Embed, int, int]:
        """Build one page of the leaderboard.

        Returns ``(embed, page, page_count)`` so a paging view can clamp itself.
        ``page`` is 0-based. ``highlight_user_id`` (the invoker) is bolded and, if
        they are off-page, their position is appended in the footer.
        """
        by = "points" if by == "points" else "xp"
        title = "🏆 Žebříček — body" if by == "points" else "🏆 Žebříček — XP"
        embed = discord.Embed(title=title, color=CLR_BRAND, timestamp=discord.utils.utcnow())

        if database_service.pool is None:
            embed.description = "Databáze není dostupná, zkus to prosím později."
            return embed, 0, 1

        total = await LevelingQueries.total_users(database_service.pool)
        if total <= 0:
            embed.description = "Zatím tu nikdo není. Buď první! 🙂"
            return embed, 0, 1

        page_size = 10
        page_count = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(int(page), page_count - 1))
        offset = page * page_size

        rows = await LevelingQueries.leaderboard(
            database_service.pool, by=by, limit=page_size, offset=offset
        )
        if not rows:
            embed.description = "Na této stránce nikdo není. 🙂"
            return embed, page, page_count

        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        label = "bodů" if by == "points" else "XP"
        lines = []
        for i, r in enumerate(rows, start=offset + 1):
            prefix = medals.get(i, f"**{i}.**")
            value = r["points"] if by == "points" else r["xp"]
            line = f"{prefix} <@{r['user_id']}> — **{value}** {label} " f"(Lvl {r['level']})"
            if highlight_user_id is not None and int(r["user_id"]) == highlight_user_id:
                line = f"➤ {line}"
            lines.append(line)
        embed.description = "\n".join(lines)

        footer = f"VŠB Discord • Stránka {page + 1}/{page_count} • {total} uživatelů"
        # If the invoker isn't shown on this page, tell them where they stand.
        if highlight_user_id is not None:
            on_page = any(int(r["user_id"]) == highlight_user_id for r in rows)
            if not on_page:
                my_rank = await LevelingQueries.get_rank(
                    database_service.pool, highlight_user_id, by=by
                )
                if my_rank is not None:
                    footer += f" • Tvoje pozice: #{my_rank}"
        embed.set_footer(text=footer)
        return embed, page, page_count

    # ------------------------------ slash ---------------------------------- #

    group = app_commands.Group(name="level", description="Levels and leaderboards")

    @group.command(name="rank", description="Show your (or someone else's) rank card")
    @app_commands.describe(user="User (optional, defaults to you)")
    async def rank(self, itx: Interaction, user: discord.Member | None = None):
        await itx.response.defer()
        target = user or itx.user
        file, fallback = await self._build_rank_card(target)
        if file is not None:
            await itx.followup.send(file=file)
        else:
            await itx.followup.send(fallback)

    @group.command(name="leaderboard", description="Top 10 by XP or points")
    @app_commands.describe(by="xp or points")
    @app_commands.choices(
        by=[
            app_commands.Choice(name="XP", value="xp"),
            app_commands.Choice(name="Points", value="points"),
        ]
    )
    async def leaderboard(self, itx: Interaction, by: str = "xp"):
        await itx.response.defer()
        embed, page, page_count = await self._build_leaderboard_embed(
            by, page=0, highlight_user_id=itx.user.id
        )
        view = None
        if page_count > 1:
            view = LeaderboardView(
                self,
                by=("points" if by == "points" else "xp"),
                page=page,
                page_count=page_count,
                owner_id=itx.user.id,
            )
        await itx.followup.send(embed=embed, view=view)

    @group.command(name="me", description="Alias for /level rank — your card")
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
        """!leaderboard [xp|points]: top 10 (with paging)."""
        by = "points" if str(by).lower() in ("points", "body", "p") else "xp"
        embed, page, page_count = await self._build_leaderboard_embed(
            by, page=0, highlight_user_id=ctx.author.id
        )
        view = None
        if page_count > 1:
            view = LeaderboardView(
                self, by=by, page=page, page_count=page_count, owner_id=ctx.author.id
            )
        await ctx.send(embed=embed, view=view)


async def setup(bot: commands.Bot):
    await bot.add_cog(LevelingCog(bot))
