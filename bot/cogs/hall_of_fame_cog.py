# bot/cogs/hall_of_fame_cog.py
"""Hall of Fame (rules from 2026-11-07).

* ⭐ from ``fame_star_threshold`` different people → straight into the Hall.
* Any reactions from ``fame_proposal_threshold`` different people → a proposal
  in the admin room with Approve / Reject buttons.
* Only messages from public, non-NSFW channels, younger than
  ``fame_max_age_days``. Private rooms (18+, #degeneral, staff, tickets) never
  leak into the public Hall.
* Deleting the original removes its Hall post too.

The old version counted any emoji, needed 20 people (the archived posts had a
median around 10), only saw messages still in the client cache, and would have
reposted from private channels.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import re
import time
from datetime import timedelta
from typing import Any

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.hof_queries import HOFQueries, qualifies_for_fame
from bot.services.logging_service import LogLevel
from bot.services.message_render_service import render_message_card

logger = logging.getLogger(__name__)

STAR_EMOJIS = frozenset({"⭐", "🌟"})
# Short reaction bursts are evaluated once; later reactions re-check at most
# this often per message (each check enumerates reactors via the API).
CHECK_DEBOUNCE_S = 3.0
CHECK_COOLDOWN_S = 30.0


# --------------------------------------------------------------------------- #
# Pure (Discord-free) helpers — easy to unit test.
# --------------------------------------------------------------------------- #


def build_hof_caption(author_name: str, total: int, jump_url: str) -> str:
    """Short companion text for a Hall of Fame post."""
    name = (author_name or "Někdo").strip() or "Někdo"
    n = max(0, int(total))
    return (
        f"🏆 **{name}** se dostal/a do Síně slávy!\n⭐ {n} reakcí · [Přejít na zprávu]({jump_url})"
    )


def hof_footer(star_threshold: int, source: str) -> str:
    """Small print under every Hall post: how posts get here."""
    how = "vybrali admini" if source == "approved" else "dostal/a hvězdičky"
    return (
        f"Sem se dostal/a, protože {how}. "
        f"⭐ Když zprávu označí hvězdičkou aspoň {max(1, star_threshold)} lidí, "
        "přidá se sem automaticky."
    )


def should_use_image(rendered: bytes | None) -> bool:
    """Post the rendered screenshot only when the render produced bytes."""
    return bool(rendered) and isinstance(rendered, (bytes, bytearray)) and len(rendered) > 0


def decide(star_voters: int, any_voters: int, star_threshold: int, proposal_threshold: int) -> str:
    """'hall' | 'propose' | 'none'. Stars win over a proposal."""
    if qualifies_for_fame(star_voters, star_threshold):
        return "hall"
    if qualifies_for_fame(any_voters, proposal_threshold):
        return "propose"
    return "none"


def is_public_source(channel: Any, excluded: set[int]) -> bool:
    """Can a message from ``channel`` be shown in the public Hall?

    Requires @everyone to see the channel (a thread inherits its parent) and
    no NSFW flag. Excluded ids are the Hall, proposal and shame channels.
    """
    if channel is None:
        return False
    parent = getattr(channel, "parent", None)
    base = parent if isinstance(channel, discord.Thread) and parent is not None else channel
    if getattr(channel, "id", None) in excluded or getattr(base, "id", None) in excluded:
        return False
    if getattr(base, "nsfw", False) or getattr(channel, "nsfw", False):
        return False
    if isinstance(channel, discord.Thread) and getattr(channel, "is_private", lambda: False)():
        return False
    guild = getattr(channel, "guild", None)
    if guild is None:
        return False
    try:
        return bool(base.permissions_for(guild.default_role).view_channel)
    except Exception:
        return False


class HofReviewButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"hof:(?P<action>approve|reject):(?P<mid>[0-9]+)",
):
    """Persistent Approve/Reject button on a proposal; survives restarts."""

    def __init__(self, action: str, message_id: int) -> None:
        approve = action == "approve"
        super().__init__(
            discord.ui.Button(
                label="Přidat do Síně slávy" if approve else "Zamítnout",
                emoji="🏆" if approve else "✖️",
                style=discord.ButtonStyle.success if approve else discord.ButtonStyle.secondary,
                custom_id=f"hof:{action}:{message_id}",
            )
        )
        self.action = action
        self.message_id = message_id

    @classmethod
    async def from_custom_id(
        cls, interaction: Interaction, item: discord.ui.Button, match: re.Match[str]
    ) -> HofReviewButton:
        return cls(match["action"], int(match["mid"]))

    async def callback(self, interaction: Interaction) -> None:
        cog = interaction.client.get_cog("HallOfFameCog")  # type: ignore[union-attr]
        if cog is None:
            await interaction.response.send_message("Síň slávy teď neběží.", ephemeral=True)
            return
        await cog.review(interaction, self.message_id, self.action == "approve")


def review_view(message_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(HofReviewButton("approve", message_id))
    view.add_item(HofReviewButton("reject", message_id))
    return view


class HallOfFameCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        cfg = bot.config
        self.embed_logger = getattr(bot, "embed_logger", None)
        # A configured channel is not consent to post; HALL_OF_FAME_ENABLED is.
        self.enabled = getattr(cfg, "hall_of_fame_enabled", False) is True
        self.hof_channel_id = int(getattr(cfg, "hall_of_fame_channel_id", 0) or 0)
        self.proposal_channel_id = int(getattr(cfg, "hall_of_fame_proposal_channel_id", 0) or 0)
        self.star_threshold = int(getattr(cfg, "fame_star_threshold", 5) or 5)
        self.proposal_threshold = int(getattr(cfg, "fame_proposal_threshold", 5) or 5)
        self.max_age = timedelta(days=int(getattr(cfg, "fame_max_age_days", 7) or 7))
        self.guild_id = int(getattr(cfg, "guild_id", 0) or 0)
        self.excluded = {
            cid
            for cid in (
                self.hof_channel_id,
                self.proposal_channel_id,
                int(getattr(cfg, "hall_of_shame_channel_id", 0) or 0),
            )
            if cid
        }
        # Owner-excluded channels; threads inherit this through is_public_source's
        # parent check.
        self.excluded.update(
            int(cid) for cid in (getattr(cfg, "hall_of_fame_excluded_channel_ids", None) or [])
        )
        self._famed: set[int] = set()
        self._famed_max = 4096
        self._last_check: dict[int, float] = {}
        self._pending: dict[int, asyncio.Task] = {}
        self._lock = asyncio.Lock()

    async def cog_load(self) -> None:
        await HOFQueries.ensure_schema(database_service.pool)
        self.bot.add_dynamic_items(HofReviewButton)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(HofReviewButton)
        for task in self._pending.values():
            task.cancel()

    # ------------------------------------------------------------------ #
    # Reaction intake
    # ------------------------------------------------------------------ #

    def _mark_famed(self, message_id: int) -> None:
        self._famed.add(message_id)
        while len(self._famed) > self._famed_max:
            self._famed.pop()

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if not self.enabled or payload.guild_id is None:
            return
        if self.guild_id and payload.guild_id != self.guild_id:
            return
        if payload.member is not None and payload.member.bot:
            return
        if payload.message_id in self._famed or payload.channel_id in self.excluded:
            return
        self._schedule(payload.channel_id, payload.message_id)

    def _schedule(self, channel_id: int, message_id: int) -> None:
        if message_id in self._pending:
            return
        last = self._last_check.get(message_id, 0.0)
        delay = max(CHECK_DEBOUNCE_S, last + CHECK_COOLDOWN_S - time.monotonic())

        async def run() -> None:
            try:
                await asyncio.sleep(delay)
                self._last_check[message_id] = time.monotonic()
                await self._evaluate(channel_id, message_id)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("HOF evaluation of %s failed: %s", message_id, e)
            finally:
                self._pending.pop(message_id, None)
                if len(self._last_check) > 2048:
                    cutoff = time.monotonic() - 600
                    for mid in [m for m, t in self._last_check.items() if t < cutoff]:
                        self._last_check.pop(mid, None)

        self._pending[message_id] = asyncio.create_task(run(), name=f"hof-{message_id}")

    async def _voters(self, message: discord.Message) -> tuple[int, int]:
        """(unique ⭐ voters, unique voters of any emoji); author and bots excluded."""
        author_id = message.author.id
        stars: set[int] = set()
        anyone: set[int] = set()
        for reaction in message.reactions:
            is_star = str(reaction.emoji) in STAR_EMOJIS
            async for user in reaction.users():
                if user.bot or user.id == author_id:
                    continue
                anyone.add(user.id)
                if is_star:
                    stars.add(user.id)
        return len(stars), len(anyone)

    async def _evaluate(self, channel_id: int, message_id: int) -> None:
        pool = database_service.pool
        if pool is None:
            return
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.HTTPException:
                return
        if not is_public_source(channel, self.excluded):
            return
        try:
            message = await channel.fetch_message(message_id)  # type: ignore[union-attr]
        except discord.HTTPException:
            return
        if message.author.bot or discord.utils.utcnow() - message.created_at > self.max_age:
            return
        if sum(r.count for r in message.reactions) < min(
            self.star_threshold, self.proposal_threshold
        ):
            return
        if await HOFQueries.was_posted(pool, message.id):
            self._mark_famed(message.id)
            return
        stars, anyone = await self._voters(message)
        verdict = decide(stars, anyone, self.star_threshold, self.proposal_threshold)
        if verdict == "hall":
            if await self._post_to_hof(message, anyone, source="stars"):
                self._mark_famed(message.id)
                await self._close_proposal(message.id, "auto", None)
        elif verdict == "propose":
            await self._propose(message, anyone)

    # ------------------------------------------------------------------ #
    # Hall post
    # ------------------------------------------------------------------ #

    async def _post_to_hof(self, message: discord.Message, total: int, *, source: str) -> bool:
        if not self.enabled or not self.hof_channel_id or database_service.pool is None:
            return False
        async with self._lock:
            if await HOFQueries.was_posted(database_service.pool, message.id):
                return False
            ch = self.bot.get_channel(self.hof_channel_id)
            if not isinstance(ch, discord.TextChannel):
                return False

            rendered: bytes | None = None
            try:
                rendered = await render_message_card(message, stars=total)
            except Exception as e:
                logger.warning("HOF render_message_card failed: %s", e)

            author_name = message.author.display_name
            emb = discord.Embed(
                title="🏆 Hall of Fame",
                description=build_hof_caption(author_name, total, message.jump_url),
                color=discord.Color.gold(),
            )
            emb.set_author(name=author_name, icon_url=message.author.display_avatar.url)
            emb.set_footer(text=hof_footer(self.star_threshold, source))
            try:
                if should_use_image(rendered):
                    assert rendered is not None
                    file = discord.File(fp=io.BytesIO(rendered), filename="fame.png")
                    emb.set_image(url="attachment://fame.png")
                    sent = await ch.send(
                        embed=emb, file=file, allowed_mentions=discord.AllowedMentions.none()
                    )
                else:
                    sent = await ch.send(embed=emb, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as e:
                logger.warning("HOF post failed: %s", e)
                return False

            inserted = await HOFQueries.record_post(
                database_service.pool,
                message_id=message.id,
                channel_id=message.channel.id,
                author_id=message.author.id,
                posted_in=ch.id,
                fame_message_id=sent.id,
                reaction_total=total,
                source=source,
            )
            if not inserted:
                with contextlib.suppress(discord.HTTPException):
                    await sent.delete()
                return False
        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="HallOfFame",
                title="Posted to HOF",
                description=f"Message {message.id} → {sent.jump_url}",
                level=LogLevel.SUCCESS,
                fields={"Reactions": str(total), "Source": source},
            )
        return True

    # ------------------------------------------------------------------ #
    # Admin proposals
    # ------------------------------------------------------------------ #

    async def _propose(self, message: discord.Message, total: int) -> None:
        pool = database_service.pool
        if pool is None or not self.proposal_channel_id:
            return
        claimed = await HOFQueries.create_proposal(
            pool,
            message_id=message.id,
            channel_id=message.channel.id,
            author_id=message.author.id,
            reactors=total,
        )
        if not claimed:
            return
        ch = self.bot.get_channel(self.proposal_channel_id)
        if not isinstance(ch, discord.TextChannel):
            return
        text = (message.content or "").strip() or "*(bez textu – příloha nebo embed)*"
        emb = discord.Embed(
            title="🏆 Návrh do Síně slávy",
            description=text[:1500],
            color=discord.Color.gold(),
            url=message.jump_url,
        )
        emb.set_author(name=message.author.display_name, icon_url=message.author.display_avatar.url)
        emb.add_field(name="Kanál", value=message.channel.mention, inline=True)
        emb.add_field(name="Reagovalo lidí", value=str(total), inline=True)
        reactions = " ".join(f"{r.emoji}×{r.count}" for r in message.reactions)[:1000]
        if reactions:
            emb.add_field(name="Reakce", value=reactions, inline=False)
        image = next(
            (a.url for a in message.attachments if (a.content_type or "").startswith("image/")),
            None,
        )
        if image:
            emb.set_image(url=image)
        emb.set_footer(text=f"⭐ od {self.star_threshold} lidí ji přidá automaticky")
        try:
            sent = await ch.send(
                embed=emb,
                view=review_view(message.id),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await HOFQueries.set_proposal_message(pool, message.id, sent.id)
        except discord.HTTPException as e:
            logger.warning("HOF proposal post failed: %s", e)

    async def _close_proposal(self, message_id: int, status: str, by: int | None) -> None:
        """Finish a pending proposal and strip its buttons."""
        pool = database_service.pool
        if pool is None:
            return
        proposal = await HOFQueries.get_proposal(pool, message_id)
        if not proposal or not await HOFQueries.decide_proposal(pool, message_id, status, by):
            return
        label = {
            "approved": f"✅ Přidáno do Síně slávy (<@{by}>)",
            "rejected": f"✖️ Zamítnuto (<@{by}>)",
            "auto": "⭐ Přidáno automaticky hvězdičkami",
            "deleted": "🗑️ Původní zpráva byla smazána",
        }.get(status, status)
        await self._edit_proposal(proposal, label)

    async def _edit_proposal(self, proposal: dict[str, Any], label: str) -> None:
        ch = self.bot.get_channel(self.proposal_channel_id)
        pid = proposal.get("proposal_message_id")
        if not isinstance(ch, discord.TextChannel) or not pid:
            return
        try:
            msg = await ch.fetch_message(int(pid))
            emb = msg.embeds[0] if msg.embeds else discord.Embed()
            emb.add_field(name="Výsledek", value=label, inline=False)
            await msg.edit(embed=emb, view=None, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            logger.debug("HOF proposal edit failed: %s", e)

    async def review(self, interaction: Interaction, message_id: int, approve: bool) -> None:
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and (perms.administrator or perms.manage_guild)):
            await interaction.response.send_message(
                "❌ Návrhy schvalují jen admini.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        pool = database_service.pool
        proposal = await HOFQueries.get_proposal(pool, message_id) if pool else None
        if not proposal or proposal["status"] != "pending":
            await interaction.followup.send("Tenhle návrh už je vyřízený.", ephemeral=True)
            return
        if not approve:
            await self._close_proposal(message_id, "rejected", interaction.user.id)
            await interaction.followup.send("Zamítnuto.", ephemeral=True)
            return
        channel = self.bot.get_channel(int(proposal["channel_id"]))
        try:
            message = await channel.fetch_message(message_id)  # type: ignore[union-attr]
        except Exception:
            await self._close_proposal(message_id, "deleted", interaction.user.id)
            await interaction.followup.send("Původní zpráva už neexistuje.", ephemeral=True)
            return
        if not self.enabled:
            await interaction.followup.send(
                "Síň slávy je vypnutá (HALL_OF_FAME_ENABLED).", ephemeral=True
            )
            return
        # The source channel may have turned private/NSFW since the proposal was made.
        if not is_public_source(channel, self.excluded):
            await interaction.followup.send(
                "Zpráva už není z veřejného kanálu, do Síně slávy nepůjde.", ephemeral=True
            )
            return
        posted = await self._post_to_hof(message, int(proposal["reactors"]), source="approved")
        await self._close_proposal(message_id, "approved", interaction.user.id)
        self._mark_famed(message_id)
        await interaction.followup.send(
            "✅ Přidáno do Síně slávy." if posted else "Zpráva už v Síni slávy je.",
            ephemeral=True,
        )

    # ------------------------------------------------------------------ #
    # Deleted originals
    # ------------------------------------------------------------------ #

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        pool = database_service.pool
        if pool is None or payload.channel_id in self.excluded:
            return
        try:
            post = await HOFQueries.get_post(pool, payload.message_id)
            if post:
                ch = self.bot.get_channel(int(post["posted_in"]))
                if isinstance(ch, discord.TextChannel):
                    with contextlib.suppress(discord.HTTPException):
                        await ch.get_partial_message(int(post["fame_message_id"])).delete()
                await HOFQueries.delete_post(pool, payload.message_id)
                self._famed.discard(payload.message_id)
            await self._close_proposal(payload.message_id, "deleted", None)
        except Exception as e:
            logger.debug("HOF delete sync failed: %s", e)

    # ------------------------------------------------------------------ #
    # Slash commands
    # ------------------------------------------------------------------ #

    group = app_commands.Group(name="hof", description="Hall of Fame – most starred messages")

    @group.command(name="top", description="Leaderboard of the most starred authors")
    @app_commands.describe(limit="Number of results (1–25)")
    async def hof_top(self, itx: Interaction, limit: int = 10):
        await itx.response.defer(ephemeral=True)
        if database_service.pool is None:
            return await itx.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        limit = max(1, min(25, limit))
        rows = await HOFQueries.leaderboard(database_service.pool, limit=limit)
        if not rows:
            return await itx.followup.send("V historii Síně slávy zatím nic není.", ephemeral=True)
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        lines = []
        for i, r in enumerate(rows, 1):
            prefix = medals.get(i, f"**{i}.**")
            lines.append(
                f"{prefix} <@{r['author_id']}> — 🏆 {r['posts']} příspěvků, ⭐ {r['stars']} reakcí"
            )
        emb = discord.Embed(
            title="🏆 Hall of Fame – top hvězdy",
            description="\n".join(lines),
            color=discord.Color.gold(),
        )
        emb.set_footer(text=f"⭐ od {self.star_threshold} lidí = automaticky v Síni slávy")
        await itx.followup.send(
            embed=emb, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )
