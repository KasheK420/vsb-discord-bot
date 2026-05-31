# bot/cogs/utility_cog.py
#
# MEE6-style utility commands as a new cog:
#   * Polls     — /poll, live vote counting via buttons (one vote/user, toggle),
#                 persistent across restarts.
#   * Reminders — /remindme, /reminders, /reminder_cancel; a tasks loop delivers
#                 due reminders (DM with channel ping fallback).
#   * Tags      — /tag_set (mod), /tag, /tag_list, /tag_delete (custom commands).
#
# Giveaways live in a sibling cog (giveaway_cog.py) for clarity.
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.utility_queries import (
    PollVoteQueries,
    ReminderQueries,
    TagQueries,
)
from bot.utils.utility_logic import (
    DurationError,
    format_duration,
    parse_duration,
    validate_poll_options,
)

logger = logging.getLogger(__name__)

# Number emojis used to label poll options on buttons (index 0..9).
NUMBER_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]

POLL_CUSTOM_PREFIX = "poll:vote:"  # custom_id = poll:vote:<option_idx>


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def build_poll_embed(question: str, options: list[str], counts: dict[int, int]) -> discord.Embed:
    """Render the poll embed with a simple live bar per option."""
    total = sum(counts.values())
    emb = discord.Embed(title="📊 Anketa", description=f"**{question}**", color=discord.Color.blurple())
    for idx, opt in enumerate(options):
        c = counts.get(idx, 0)
        pct = (c / total * 100) if total else 0
        filled = int(round(pct / 10))
        bar = "█" * filled + "░" * (10 - filled)
        emb.add_field(
            name=f"{NUMBER_EMOJIS[idx]} {opt}",
            value=f"`{bar}` {c} hlasů ({pct:.0f}%)",
            inline=False,
        )
    emb.set_footer(text=f"Celkem hlasů: {total} • jeden hlas na osobu (lze přepnout)")
    return emb


class PollView(discord.ui.View):
    """Persistent voting view. One button per option; custom_id encodes the
    option index so the view can be rebuilt from DB after a restart."""

    def __init__(self, options: list[str], cog: "UtilityCog") -> None:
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
    """Polls, reminders a tagy (custom příkazy)."""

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
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[Utility] poll view re-register failed: {e}")

        if not self.check_reminders.is_running():
            self.check_reminders.start()

        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            for grp in (self.poll_group, self.tag_group, self.reminder_group):
                self.bot.tree.add_command(grp, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:  # noqa: BLE001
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
    poll_group = app_commands.Group(name="poll", description="Ankety")

    @poll_group.command(name="create", description="Vytvoří anketu (2–10 možností).")
    @app_commands.describe(
        otazka="Otázka ankety",
        moznosti="Možnosti oddělené středníkem ; (např. Ano; Ne; Možná)",
    )
    async def poll_create(self, itx: Interaction, otazka: str, moznosti: str) -> None:
        raw_opts = [p for p in moznosti.split(";")]
        try:
            options = validate_poll_options(raw_opts)
        except ValueError as e:
            return await itx.response.send_message(str(e), ephemeral=True)

        view = PollView(options, self)
        emb = build_poll_embed(otazka, options, {})
        await itx.response.send_message(embed=emb, view=view)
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

    async def _handle_poll_vote(self, itx: Interaction, option_idx: int) -> None:
        pool = database_service.pool
        message_id = itx.message.id if itx.message else None
        if message_id is None:
            return await itx.response.send_message("Nelze určit anketu.", ephemeral=True)
        poll = await PollVoteQueries.get_poll(pool, message_id)
        if not poll or poll.get("closed"):
            return await itx.response.send_message("Tato anketa je uzavřená.", ephemeral=True)

        result = await PollVoteQueries.toggle_vote(pool, message_id, itx.user.id, option_idx)
        counts = await PollVoteQueries.vote_counts(pool, message_id)
        emb = build_poll_embed(poll["question"], poll["options"], counts)
        try:
            await itx.response.edit_message(embed=emb)
        except Exception:  # noqa: BLE001
            # If we can't edit (e.g. token), fall back to ephemeral ack.
            if not itx.response.is_done():
                await itx.response.send_message("Hlas zaznamenán.", ephemeral=True)

        ack = {
            "added": "✅ Hlas přidán.",
            "changed": "🔁 Hlas přepnut.",
            "removed": "➖ Hlas odebrán.",
        }.get(result, "Hlas zaznamenán.")
        try:
            await itx.followup.send(ack, ephemeral=True)
        except Exception:  # noqa: BLE001
            pass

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
            option_idx = int(cid[len(POLL_CUSTOM_PREFIX):])
        except ValueError:
            return
        await self._handle_poll_vote(itx, option_idx)

    # ------------------------------------------------------------- Reminders #
    reminder_group = app_commands.Group(name="remind", description="Připomínky")

    @reminder_group.command(name="me", description="Nastaví připomínku (např. 10m, 2h, 1d).")
    @app_commands.describe(za="Za jak dlouho (10m / 2h / 1d / 30s)", text="Co připomenout")
    async def remind_me(self, itx: Interaction, za: str, text: str) -> None:
        try:
            seconds = parse_duration(za)
        except DurationError as e:
            return await itx.response.send_message(str(e), ephemeral=True)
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
            f"(<t:{int(due_at.timestamp())}:R>)."
            + (f" ID: `{rid}`" if rid else ""),
            ephemeral=True,
        )

    @reminder_group.command(name="list", description="Seznam tvých připomínek.")
    async def remind_list(self, itx: Interaction) -> None:
        rows = await ReminderQueries.list_for_user(database_service.pool, itx.user.id)
        if not rows:
            return await itx.response.send_message("Nemáš žádné připomínky.", ephemeral=True)
        lines = []
        for r in rows:
            due = r["due_at"]
            ts = int(due.replace(tzinfo=due.tzinfo or timezone.utc).timestamp())
            lines.append(f"`#{r['id']}` — <t:{ts}:R> — {r['text']}")
        await itx.response.send_message("\n".join(lines)[:1950], ephemeral=True)

    @reminder_group.command(name="cancel", description="Zruší připomínku podle ID.")
    @app_commands.describe(reminder_id="ID připomínky (viz /remind list)")
    async def remind_cancel(self, itx: Interaction, reminder_id: int) -> None:
        ok = await ReminderQueries.cancel(database_service.pool, reminder_id, itx.user.id)
        if ok:
            await itx.response.send_message(f"🗑️ Připomínka `#{reminder_id}` zrušena.", ephemeral=True)
        else:
            await itx.response.send_message(
                "Připomínka nenalezena (nebo není tvoje).", ephemeral=True
            )

    @tasks.loop(seconds=30)
    async def check_reminders(self) -> None:
        try:
            due = await ReminderQueries.due(database_service.pool)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[Utility] reminder due query failed: {e}")
            return
        for r in due:
            try:
                await self._deliver_reminder(r)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[Utility] reminder deliver failed id={r.get('id')}: {e}")
            finally:
                await ReminderQueries.mark_delivered(database_service.pool, int(r["id"]))

    async def _deliver_reminder(self, r: dict) -> None:
        user = self.bot.get_user(int(r["user_id"]))
        if user is None:
            try:
                user = await self.bot.fetch_user(int(r["user_id"]))
            except Exception:  # noqa: BLE001
                user = None
        content = f"⏰ **Připomínka:** {r['text']}"
        # Prefer DM; on failure fall back to the original channel with a ping.
        if user is not None:
            try:
                await user.send(content)
                return
            except Exception:  # noqa: BLE001
                pass
        channel = self.bot.get_channel(int(r["channel_id"]))
        if channel is not None:
            try:
                await channel.send(f"<@{r['user_id']}> {content}")
            except Exception:  # noqa: BLE001
                pass

    @check_reminders.before_loop
    async def _before_reminders(self) -> None:
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ Tags #
    tag_group = app_commands.Group(name="tag", description="Vlastní textové příkazy")

    @tag_group.command(name="get", description="Zobrazí tag.")
    @app_commands.describe(nazev="Název tagu")
    async def tag_get(self, itx: Interaction, nazev: str) -> None:
        name = nazev.strip().lower()
        row = await TagQueries.get_tag(database_service.pool, itx.guild_id or 0, name)
        if not row:
            return await itx.response.send_message(f"Tag `{name}` neexistuje.", ephemeral=True)
        await itx.response.send_message(row["content"][:2000])

    @tag_group.command(name="set", description="Vytvoří/upraví tag (mod/admin).")
    @app_commands.describe(nazev="Název tagu", obsah="Obsah, který se vypíše")
    async def tag_set(self, itx: Interaction, nazev: str, obsah: str) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_mod(itx.user):
            return await itx.response.send_message("⛔ Jen pro mody/adminy.", ephemeral=True)
        name = nazev.strip().lower()
        if not name or len(name) > 64:
            return await itx.response.send_message("Neplatný název tagu (1–64 znaků).", ephemeral=True)
        await TagQueries.set_tag(
            database_service.pool,
            guild_id=itx.guild_id or 0,
            name=name,
            content=obsah,
            author_id=itx.user.id,
        )
        await itx.response.send_message(f"✅ Tag `{name}` uložen.", ephemeral=True)

    @tag_group.command(name="delete", description="Smaže tag (mod/admin).")
    @app_commands.describe(nazev="Název tagu")
    async def tag_delete(self, itx: Interaction, nazev: str) -> None:
        if not isinstance(itx.user, discord.Member) or not self._is_mod(itx.user):
            return await itx.response.send_message("⛔ Jen pro mody/adminy.", ephemeral=True)
        name = nazev.strip().lower()
        ok = await TagQueries.delete_tag(database_service.pool, itx.guild_id or 0, name)
        await itx.response.send_message(
            f"🗑️ Tag `{name}` smazán." if ok else f"Tag `{name}` neexistuje.",
            ephemeral=True,
        )

    @tag_group.command(name="list", description="Seznam tagů na serveru.")
    async def tag_list(self, itx: Interaction) -> None:
        rows = await TagQueries.list_tags(database_service.pool, itx.guild_id or 0)
        if not rows:
            return await itx.response.send_message("Žádné tagy zatím nejsou.", ephemeral=True)
        names = ", ".join(f"`{r['name']}`" for r in rows)
        await itx.response.send_message(f"**Tagy:** {names}"[:1950], ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(UtilityCog(bot))
