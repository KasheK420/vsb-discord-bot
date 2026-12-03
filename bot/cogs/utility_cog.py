"""MEE6-style utility commands as a new cog:
  * Polls     — /poll create|end, live vote counting via buttons (one vote/user,
                toggle), persistent across restarts.
  * Reminders — /remind me|list|cancel; a tasks loop delivers
                due reminders (DM with channel ping fallback).
  * Tags      — /tag get|raw|list, /tag-admin set|delete (mod) (custom commands).

Giveaways live in a sibling cog (giveaway_cog.py) for clarity.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime, timedelta

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.utility_queries import PollVoteQueries, ReminderQueries, TagQueries
from bot.utils.utility_logic import (
    MAX_REMINDERS_PER_USER,
    MAX_TAG_CONTENT_LEN,
    DurationError,
    TagNameError,
    format_duration,
    normalize_tag_name,
    parse_duration,
    poll_results,
    sanitize_mentions,
    validate_poll_options,
)

logger = logging.getLogger(__name__)

# Number emojis used to label poll options on buttons (index 0..9).
NUMBER_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]

POLL_CUSTOM_PREFIX = "poll:vote:"  # custom_id = poll:vote:<option_idx>

# Never let user-supplied poll/tag content ping anyone.
NO_MENTIONS = discord.AllowedMentions.none()

# Unified embed palette (a convention shared across cogs).
CLR_INFO = 0x3498DB
CLR_BRAND = 0x1ABC9C
CLR_NEUTRAL = 0x95A5A6


def _utcnow() -> datetime:
    return datetime.now(UTC)


def build_poll_embed(
    question: str,
    options: list[str],
    counts: dict[int, int],
    *,
    closed: bool = False,
) -> discord.Embed:
    """Render the poll embed with a simple live bar per option.

    Only the first ``len(NUMBER_EMOJIS)`` options are rendered (defensive — the
    creation path already caps options, but a stale DB row must not IndexError).
    """
    total = sum(counts.values())
    title = "📊 Anketa (uzavřená)" if closed else "📊 Anketa"
    color = CLR_NEUTRAL if closed else CLR_INFO
    emb = discord.Embed(
        title=title,
        description=f"**{sanitize_mentions(question)}**",
        color=color,
        timestamp=_utcnow(),
    )
    for idx, opt in enumerate(options[: len(NUMBER_EMOJIS)]):
        c = counts.get(idx, 0)
        pct = (c / total * 100) if total else 0
        filled = round(pct / 10)
        bar = "█" * filled + "░" * (10 - filled)
        emb.add_field(
            name=f"{NUMBER_EMOJIS[idx]} {sanitize_mentions(opt)}",
            value=f"`{bar}` {c} hlasů ({pct:.0f}%)",
            inline=False,
        )
    footer = (
        f"VŠB Discord • Celkem hlasů: {total} • anketa uzavřena"
        if closed
        else f"VŠB Discord • Celkem hlasů: {total} • jeden hlas na osobu (lze přepnout)"
    )
    emb.set_footer(text=footer)
    return emb


class PollView(discord.ui.View):
    """Persistent voting view. One button per option; custom_id encodes the
    option index so the view can be rebuilt from DB after a restart."""

    def __init__(self, options: list[str], cog: UtilityCog) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        for idx, opt in enumerate(options[: len(NUMBER_EMOJIS)]):
            self.add_item(
                discord.ui.Button(
                    label=opt[:80],
                    emoji=NUMBER_EMOJIS[idx],
                    style=discord.ButtonStyle.secondary,
                    custom_id=f"{POLL_CUSTOM_PREFIX}{idx}",
                )
            )

    # All buttons route through the cog's interaction handler via the bot's
    # dispatch; we attach a callback per item below in __init__ is not trivial
    # for dynamic buttons, so we override interaction_check + on button press
    # through the cog listener instead.


class UtilityCog(commands.Cog):
    """Polls, reminders and tags (custom commands)."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.admin_role_id = getattr(bot.config, "admin_role_id", 0)
        self.moderator_role_id = getattr(bot.config, "moderator_role_id", 0)

    async def cog_load(self) -> None:
        pool = database_service.pool
        await PollVoteQueries.ensure_schema(pool)
        await ReminderQueries.ensure_schema(pool)
        await TagQueries.ensure_schema(pool)

        # Re-register persistent poll views from the DB so buttons survive restarts.
        try:
            for poll in await PollVoteQueries.all_open_polls(pool):
                self.bot.add_view(
                    PollView(poll["options"], self), message_id=int(poll["message_id"])
                )
        except Exception as e:
            logger.warning(f"[Utility] poll view re-register failed: {e}")

        if not self.check_reminders.is_running():
            self.check_reminders.start()

        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            for grp in (
                self.poll_group,
                self.tag_group,
                self.tag_admin_group,
                self.reminder_group,
            ):
                self.bot.tree.add_command(grp, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"[Utility] command sync: {e}")

    async def cog_unload(self) -> None:
        if self.check_reminders.is_running():
            self.check_reminders.cancel()

    def _is_mod(self, member: discord.Member) -> bool:
        if member.guild_permissions.manage_messages or member.guild_permissions.administrator:
            return True
        wanted = {self.admin_role_id, self.moderator_role_id} - {0}
        return any(r.id in wanted for r in getattr(member, "roles", []))

    # ----------------------------------------------------------------- Polls #
    poll_group = app_commands.Group(name="poll", description="Polls")

    @poll_group.command(name="create", description="Create a poll (2–10 options)")
    @app_commands.rename(otazka="question", moznosti="options")
    @app_commands.describe(
        otazka="Poll question",
        moznosti="Options separated by semicolons ; (e.g. Yes; No; Maybe)",
    )
    async def poll_create(self, itx: Interaction, otazka: str, moznosti: str) -> None:
        raw_opts = list(moznosti.split(";"))
        try:
            options = validate_poll_options(raw_opts)
        except ValueError as e:
            return await itx.response.send_message(str(e), ephemeral=True)

        view = PollView(options, self)
        emb = build_poll_embed(otazka, options, {})
        await itx.response.send_message(embed=emb, view=view, allowed_mentions=NO_MENTIONS)
        msg = await itx.original_response()

        await PollVoteQueries.create_poll(
            database_service.pool,
            message_id=msg.id,
            channel_id=msg.channel.id,
            guild_id=itx.guild_id or 0,
            author_id=itx.user.id,
            question=otazka,
            options=options,
        )

    @poll_group.command(name="end", description="End a poll (author or mod)")
    @app_commands.describe(message_id="Poll message ID (right-click → Copy Message ID)")
    async def poll_end(self, itx: Interaction, message_id: str) -> None:
        pool = database_service.pool
        try:
            mid = int(message_id)
        except ValueError:
            return await itx.response.send_message("Neplatné ID zprávy.", ephemeral=True)
        poll = await PollVoteQueries.get_poll(pool, mid)
        if not poll:
            return await itx.response.send_message("Anketa nenalezena.", ephemeral=True)
        if poll.get("closed"):
            return await itx.response.send_message("Anketa je už uzavřená.", ephemeral=True)

        is_author = poll.get("author_id") == itx.user.id
        is_mod = isinstance(itx.user, discord.Member) and self._is_mod(itx.user)
        if not (is_author or is_mod):
            return await itx.response.send_message(
                "⛔ Anketu může ukončit jen její autor nebo mod.", ephemeral=True
            )

        await itx.response.defer(ephemeral=True)
        await PollVoteQueries.close_poll(pool, mid)
        counts = await PollVoteQueries.vote_counts(pool, mid)

        # Update the original poll message: closed embed, buttons removed.
        channel = self.bot.get_channel(int(poll["channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(poll["channel_id"]))
            except Exception:
                channel = None
        if channel is not None:
            try:
                orig = await channel.fetch_message(mid)
                emb = build_poll_embed(poll["question"], poll["options"], counts, closed=True)
                await orig.edit(embed=emb, view=None, allowed_mentions=NO_MENTIONS)
                summary = poll_results(poll["question"], poll["options"], counts)
                await channel.send(sanitize_mentions(summary), allowed_mentions=NO_MENTIONS)
            except Exception as e:
                logger.warning(f"[Utility] poll end edit failed mid={mid}: {e}")

        await itx.followup.send("✅ Anketa ukončena.", ephemeral=True)

    async def _handle_poll_vote(self, itx: Interaction, option_idx: int) -> None:
        pool = database_service.pool
        message_id = itx.message.id if itx.message else None
        if message_id is None:
            return await itx.response.send_message("Nelze určit anketu.", ephemeral=True)
        poll = await PollVoteQueries.get_poll(pool, message_id)
        if not poll or poll.get("closed"):
            return await itx.response.send_message("Tato anketa je uzavřená.", ephemeral=True)

        # Guard against a stale option index (e.g. poll edited / button reused).
        if option_idx < 0 or option_idx >= len(poll["options"]):
            return await itx.response.send_message("Neplatná možnost.", ephemeral=True)

        result = await PollVoteQueries.toggle_vote(pool, message_id, itx.user.id, option_idx)
        counts = await PollVoteQueries.vote_counts(pool, message_id)
        emb = build_poll_embed(poll["question"], poll["options"], counts)

        ack = {
            "added": "✅ Hlas přidán.",
            "changed": "🔁 Hlas přepnut.",
            "removed": "➖ Hlas odebrán.",
        }.get(result, "Hlas zaznamenán.")

        # Update the public message in place; confirm privately to the voter.
        try:
            await itx.response.edit_message(embed=emb, allowed_mentions=NO_MENTIONS)
            with contextlib.suppress(Exception):
                await itx.followup.send(ack, ephemeral=True)
        except Exception:
            # Couldn't edit (expired token etc.) — at least acknowledge once.
            if not itx.response.is_done():
                await itx.response.send_message(ack, ephemeral=True)

    @commands.Cog.listener()
    async def on_interaction(self, itx: Interaction) -> None:
        """Route poll button clicks (dynamic custom_ids) to the vote handler."""
        if itx.type != discord.InteractionType.component:
            return
        data = itx.data or {}
        cid = data.get("custom_id", "")
        if not cid.startswith(POLL_CUSTOM_PREFIX):
            return
        try:
            option_idx = int(cid[len(POLL_CUSTOM_PREFIX) :])
        except ValueError:
            return
        await self._handle_poll_vote(itx, option_idx)

    # ------------------------------------------------------------- Reminders #
    reminder_group = app_commands.Group(name="remind", description="Reminders")

    @reminder_group.command(name="me", description="Set a reminder (e.g. 10m, 2h, 1d)")
    @app_commands.rename(za="after")
    @app_commands.describe(
        za="How long from now (10m / 2h / 1d / 30s)", text="What to remind you of"
    )
    async def remind_me(self, itx: Interaction, za: str, text: str) -> None:
        try:
            seconds = parse_duration(za)
        except DurationError as e:
            return await itx.response.send_message(str(e), ephemeral=True)

        text = text.strip()
        if not text:
            return await itx.response.send_message(
                "Text připomínky nesmí být prázdný.", ephemeral=True
            )
        if len(text) > 1000:
            return await itx.response.send_message(
                "Text připomínky je příliš dlouhý (max 1000 znaků).", ephemeral=True
            )

        # Cap pending reminders per user to prevent spam.
        existing = await ReminderQueries.count_for_user(database_service.pool, itx.user.id)
        if existing >= MAX_REMINDERS_PER_USER:
            return await itx.response.send_message(
                f"Máš už {existing} aktivních připomínek (max {MAX_REMINDERS_PER_USER}). "
                "Nějaké nejdřív zruš přes `/remind cancel`.",
                ephemeral=True,
            )

        due_at = _utcnow() + timedelta(seconds=seconds)
        rid = await ReminderQueries.add(
            database_service.pool,
            user_id=itx.user.id,
            channel_id=itx.channel_id or 0,
            guild_id=itx.guild_id,
            text=text,
            due_at=due_at,
        )
        await itx.response.send_message(
            f"⏰ Připomenu ti to za **{format_duration(seconds)}** "
            f"(<t:{int(due_at.timestamp())}:R>)." + (f" ID: `{rid}`" if rid else ""),
            ephemeral=True,
        )

    @reminder_group.command(name="list", description="List your reminders")
    async def remind_list(self, itx: Interaction) -> None:
        rows = await ReminderQueries.list_for_user(database_service.pool, itx.user.id)
        if not rows:
            return await itx.response.send_message("Nemáš žádné připomínky.", ephemeral=True)
        lines = []
        for r in rows:
            due = r["due_at"]
            # asyncpg returns tz-aware datetimes; treat any naive value as UTC.
            if due.tzinfo is None:
                due = due.replace(tzinfo=UTC)
            ts = int(due.timestamp())
            preview = sanitize_mentions(r["text"])[:80]
            lines.append(f"`#{r['id']}` — <t:{ts}:R> — {preview}")
        emb = discord.Embed(
            title=f"⏰ Tvoje připomínky ({len(rows)})",
            description="\n".join(lines)[:4000],
            color=CLR_INFO,
            timestamp=_utcnow(),
        )
        emb.set_thumbnail(url=itx.user.display_avatar.url)
        emb.set_footer(text="VŠB Discord • Připomínky")
        await itx.response.send_message(embed=emb, ephemeral=True, allowed_mentions=NO_MENTIONS)

    @reminder_group.command(name="cancel", description="Cancel a reminder by ID")
    @app_commands.describe(reminder_id="Reminder ID (see /remind list)")
    async def remind_cancel(self, itx: Interaction, reminder_id: int) -> None:
        ok = await ReminderQueries.cancel(database_service.pool, reminder_id, itx.user.id)
        if ok:
            await itx.response.send_message(
                f"🗑️ Připomínka `#{reminder_id}` zrušena.", ephemeral=True
            )
        else:
            await itx.response.send_message(
                "Připomínka nenalezena (nebo není tvoje).", ephemeral=True
            )

    @tasks.loop(seconds=30)
    async def check_reminders(self) -> None:
        try:
            due = await ReminderQueries.due(database_service.pool)
        except Exception as e:
            logger.debug(f"[Utility] reminder due query failed: {e}")
            return
        for r in due:
            try:
                ok = await self._deliver_reminder(r)
                if not ok:
                    logger.warning(
                        f"[Utility] reminder id={r.get('id')} undeliverable (DM closed + no channel)"
                    )
            except Exception as e:
                logger.warning(f"[Utility] reminder deliver failed id={r.get('id')}: {e}")
            finally:
                # Always mark delivered to avoid an infinite redelivery loop. A DB
                # error here must not escape: it would stop the whole task loop.
                try:
                    await ReminderQueries.mark_delivered(database_service.pool, int(r["id"]))
                except Exception as e:
                    logger.warning(f"[Utility] mark_delivered failed id={r.get('id')}: {e}")

    async def _deliver_reminder(self, r: dict) -> bool:
        """Deliver one reminder. Returns True if it reached the user somehow."""
        user = self.bot.get_user(int(r["user_id"]))
        if user is None:
            try:
                user = await self.bot.fetch_user(int(r["user_id"]))
            except Exception:
                user = None
        safe_text = sanitize_mentions(r["text"])
        content = f"⏰ **Připomínka:** {safe_text}"
        # Prefer DM; on failure fall back to the original channel with a ping.
        if user is not None:
            try:
                await user.send(content, allowed_mentions=NO_MENTIONS)
                return True
            except Exception:
                pass
        channel = self.bot.get_channel(int(r["channel_id"])) if r.get("channel_id") else None
        if channel is not None:
            try:
                # Ping only the target user, never roles/everyone.
                await channel.send(
                    f"<@{r['user_id']}> {content}",
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False, roles=False, users=True
                    ),
                )
                return True
            except Exception:
                pass
        return False

    @check_reminders.before_loop
    async def _before_reminders(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ Tags #
    tag_group = app_commands.Group(name="tag", description="Custom text snippets")
    # Discord honours default_permissions only on top-level groups, so the
    # mod-only subcommands live in a sibling group (still checked in-handler).
    tag_admin_group = app_commands.Group(
        name="tag-admin",
        description="Manage custom text snippets (mods)",
        default_permissions=discord.Permissions(manage_messages=True),
        guild_only=True,
    )

    TAGS_PER_PAGE = 25

    @tag_group.command(name="get", description="Show a tag")
    @app_commands.rename(nazev="name")
    @app_commands.describe(nazev="Tag name")
    async def tag_get(self, itx: Interaction, nazev: str) -> None:
        try:
            name = normalize_tag_name(nazev)
        except TagNameError as e:
            return await itx.response.send_message(str(e), ephemeral=True)
        row = await TagQueries.get_tag(database_service.pool, itx.guild_id or 0, name)
        if not row:
            return await itx.response.send_message(f"Tag `{name}` neexistuje.", ephemeral=True)
        # Defang mentions both in content and via allowed_mentions (defence-in-depth).
        await itx.response.send_message(
            sanitize_mentions(row["content"])[:2000],
            allowed_mentions=NO_MENTIONS,
        )

    @tag_group.command(name="raw", description="Show the raw tag content (for editing)")
    @app_commands.rename(nazev="name")
    @app_commands.describe(nazev="Tag name")
    async def tag_raw(self, itx: Interaction, nazev: str) -> None:
        try:
            name = normalize_tag_name(nazev)
        except TagNameError as e:
            return await itx.response.send_message(str(e), ephemeral=True)
        row = await TagQueries.get_tag(database_service.pool, itx.guild_id or 0, name)
        if not row:
            return await itx.response.send_message(f"Tag `{name}` neexistuje.", ephemeral=True)
        # Wrap in a code block so it's safe to copy back into /tag-admin set.
        raw = row["content"].replace("`", "ˋ")[:1900]
        await itx.response.send_message(
            f"Surový obsah `{name}` (použití: {row.get('uses', 0)}×):\n```\n{raw}\n```",
            ephemeral=True,
        )

    @tag_admin_group.command(name="set", description="Create or edit a tag")
    @app_commands.rename(nazev="name", obsah="content")
    @app_commands.describe(nazev="Tag name", obsah="Content the tag will print")
    async def tag_set(self, itx: Interaction, nazev: str, obsah: str) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_mod(itx.user):
            return await itx.response.send_message("⛔ Jen pro mody/adminy.", ephemeral=True)
        try:
            name = normalize_tag_name(nazev)
        except TagNameError as e:
            return await itx.response.send_message(str(e), ephemeral=True)
        obsah = obsah.strip()
        if not obsah:
            return await itx.response.send_message("Obsah tagu nesmí být prázdný.", ephemeral=True)
        if len(obsah) > MAX_TAG_CONTENT_LEN:
            return await itx.response.send_message(
                f"Obsah tagu je příliš dlouhý (max {MAX_TAG_CONTENT_LEN} znaků).", ephemeral=True
            )
        # Reserve sub-command words so a tag can't shadow them in mental models.
        if name in {"get", "set", "delete", "list", "raw"}:
            return await itx.response.send_message(
                f"Název `{name}` je rezervovaný, zvol jiný.", ephemeral=True
            )
        existed = (
            await TagQueries.get_tag(database_service.pool, itx.guild_id or 0, name) is not None
        )
        await TagQueries.set_tag(
            database_service.pool,
            guild_id=itx.guild_id or 0,
            name=name,
            content=obsah,
            author_id=itx.user.id,
        )
        verb = "upraven" if existed else "uložen"
        await itx.response.send_message(f"✅ Tag `{name}` {verb}.", ephemeral=True)

    @tag_admin_group.command(name="delete", description="Delete a tag")
    @app_commands.rename(nazev="name")
    @app_commands.describe(nazev="Tag name")
    async def tag_delete(self, itx: Interaction, nazev: str) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_mod(itx.user):
            return await itx.response.send_message("⛔ Jen pro mody/adminy.", ephemeral=True)
        try:
            name = normalize_tag_name(nazev)
        except TagNameError as e:
            return await itx.response.send_message(str(e), ephemeral=True)
        ok = await TagQueries.delete_tag(database_service.pool, itx.guild_id or 0, name)
        await itx.response.send_message(
            f"🗑️ Tag `{name}` smazán." if ok else f"Tag `{name}` neexistuje.",
            ephemeral=True,
        )

    @tag_group.command(name="list", description="List tags on this server")
    @app_commands.rename(stranka="page")
    @app_commands.describe(stranka="Page number (default 1)")
    async def tag_list(self, itx: Interaction, stranka: int = 1) -> None:
        rows = await TagQueries.list_tags(database_service.pool, itx.guild_id or 0)
        if not rows:
            return await itx.response.send_message("Žádné tagy zatím nejsou.", ephemeral=True)

        per = self.TAGS_PER_PAGE
        total_pages = max(1, (len(rows) + per - 1) // per)
        page = max(1, min(stranka, total_pages))
        chunk = rows[(page - 1) * per : page * per]
        # Show usage counts so popular tags are visible.
        body = "\n".join(f"`{r['name']}` — {r.get('uses', 0)}×" for r in chunk)
        emb = discord.Embed(
            title=f"🏷️ Tagy ({len(rows)})",
            description=body[:4000],
            color=CLR_BRAND,
        )
        emb.set_footer(text=f"VŠB Discord • Tagy • Stránka {page}/{total_pages}")
        await itx.response.send_message(embed=emb, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(UtilityCog(bot))
