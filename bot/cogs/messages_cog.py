"""Messages the server configures from the web (contract
docs/database-contract.md §3.2 and §7):

  * welcome and goodbye message      — section ``messages.welcome`` / ``goodbye``
  * automatic roles on join          — section ``messages.autorole``, and that
    AS THE ONLY SOURCE: `onboarding_extras_cog` had its own table, both paths
    ran side by side and a newcomer got the union. Since 2026-07-28 only this
    cog hands out roles and the `/autorole` command writes here (see
    `migrate_legacy_autoroles`).
  * keyword reactions                — section ``messages.keywords``
  * scheduled and recurring messages — table ``scheduled_messages``

WHY EVERYTHING IS IN ONE COG
----------------------------
These are four features but one idea: "the web wrote a message, the bot sends it".
They share payload validation (§5.1), variable substitution, one channel
resolution path and one failure policy. Split into four cogs, those four copies
would drift apart.

FAILURE POLICY (applies to the whole file)
------------------------------------------
  * EVERYTHING IS OFF until the web turns it on. The cog always loads, but
    with the default configuration it sends nothing and assigns nothing.
  * Bad configuration is DATA, not an exception: an invalid regex, a deleted
    channel or a role above the bot mean a skipped rule and a log line.
  * A scheduled message never retries forever. An unusable payload or an
    impossible time disables the schedule and writes why into `last_error`, so
    the web can show it next to the row.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import UTC, datetime
from typing import Any

import discord
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.scheduled_messages_queries import ScheduledMessagesQueries
from bot.utils.channel_guard import refuse_and_log
from bot.utils.messages_config import (
    MESSAGES_DEFAULTS,
    compile_command_rules,
    compile_keyword_rules,
    merge_legacy_autoroles,
    normalize_messages_config,
    parse_command_invocation,
    rule_applies,
    rule_matches,
    validate_message_payload,
)
from bot.utils.panel_payload import describe_errors
from bot.utils.schedule_logic import is_stale_once, plan_next_run
from bot.utils.variables import build_context, highest_role_name, render_spec

logger = logging.getLogger(__name__)

#: How often to check for due scheduled messages. Thirty seconds is a compromise:
#: cron keeps minute precision and the database gets two queries per minute.
SCHEDULE_INTERVAL_S = 30.0
SCHEDULE_BATCH = 50

#: Messages to public channels echo the user's name. A mention of a specific
#: person may go through, a mass @everyone/@here never — not even if someone put
#: it in their nickname or in the welcome text.
_MENTIONS = discord.AllowedMentions(users=True, roles=False, everyone=False)


def message_kwargs(spec: dict[str, Any]) -> dict[str, Any]:
    """
    Validated spec -> arguments for ``channel.send``.

    No ``view``: messages from this section have no components (see
    :func:`bot.utils.messages_config.validate_message_payload`). If they had any,
    they would need a persistent view, and that has its own life in
    ``web_panels_cog``.
    """
    embed = discord.Embed.from_dict(spec["embed"]) if spec.get("embed") else None
    return {"content": spec.get("content") or None, "embed": embed}


class MessagesCog(commands.Cog):
    """Welcome, goodbye, autoroles, keywords and scheduled messages."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        # Default state = everything off. Until the first overlay load finishes,
        # the cog exists but does nothing.
        self.cfg = normalize_messages_config(MESSAGES_DEFAULTS)
        self._reloads = -1
        # Compiled keyword rules. Compiled when the configuration reloads, not
        # on every message.
        self._rules: list[dict[str, Any]] = []
        self._rule_problems: list[str] = []
        # Custom commands: name -> command map, for O(1) lookup in on_message.
        self._cmds: dict[str, dict[str, Any]] = {}
        self._cmd_problems: list[str] = []
        # (rule id, channel id) -> when it last fired. Shared with commands;
        # command keys have the "cmd:" prefix, so the namespaces never collide.
        self._kw_cooldown: dict[tuple[str, int], float] = {}
        self._task: asyncio.Task | None = None
        self.sent = 0
        self.failed = 0

    # ------------------------------------------------------------------ #
    # Configuration
    # ------------------------------------------------------------------ #

    def _refresh(self) -> None:
        """
        Pick up the new ``messages`` section after the 60s overlay poll.

        Cheap: it recomputes only when the config service's reload counter has
        moved. A broken service (DB outage) leaves the current configuration
        alone — keyword reactions must not stop working just because the
        database is gone for a minute.
        """
        try:
            from bot.services.bot_config_service import get_config_service

            service = get_config_service()
            if service is None or service.reloads == self._reloads:
                return
            self._reloads = service.reloads
            self.cfg = normalize_messages_config(service.section("messages"))
            rules, problems = compile_keyword_rules(self.cfg["keywords"]["rules"])
            self._rules = rules
            self._rule_problems = problems
            cmds, cmd_problems = compile_command_rules(self.cfg["commands"]["rules"])
            self._cmds = cmds
            self._cmd_problems = cmd_problems
            for problem in (*problems, *cmd_problems):
                logger.warning("[Messages] %s", problem)
            self._kw_cooldown.clear()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("[Messages] přenačtení konfigurace selhalo (držím starou): %s", e)

    async def cog_load(self) -> None:
        try:
            await ScheduledMessagesQueries.ensure_schema(database_service.pool)
        except Exception as e:
            logger.error("[Messages] ensure_schema selhalo (nefatální): %s", e)
        try:
            from bot.services.bot_config_service import get_config_service

            service = get_config_service()
            if service is not None:
                service.register_defaults("messages", MESSAGES_DEFAULTS)
                await service.reload(force=True)
                self._refresh()
                logger.info("[Messages] sekce 'messages' zaregistrována (editovatelná z webu)")
                await self.migrate_legacy_autoroles(service)
        except Exception as e:
            logger.warning("[Messages] registrace konfigurace selhala (jedu na výchozím): %s", e)
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="scheduled-messages")

    async def cog_unload(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def migrate_legacy_autoroles(self, service: Any) -> bool:
        """
        One-time merge of the old `autorole_config` table into the configuration.

        Until now automatic roles had two independent sources and a new member
        got their UNION (see the comment at
        :func:`bot.utils.messages_config.merge_legacy_autoroles`). After the
        migration the only source of truth is the ``messages.autorole`` section.

        Flow: read the table -> if it has anything, write the union into the
        overlay -> empty the table. An empty table IS the "done" marker, so the
        migration cannot run a second time and resurrect roles the admin has
        since removed from the configuration. If the config write fails, the
        table is not cleared and it is retried on the next start.

        Never raises: the bot must start even with a broken database.
        """
        pool = database_service.pool
        if pool is None or service is None:
            return False
        try:
            guild_id = int(getattr(getattr(self.bot, "config", None), "guild_id", 0) or 0)
        except (TypeError, ValueError):
            guild_id = 0
        if not guild_id:
            return False

        try:
            from bot.database.queries.onboarding_extras_queries import OnboardingExtrasQueries

            human = await OnboardingExtrasQueries.get_autoroles(pool, guild_id)
            bots = await OnboardingExtrasQueries.get_autoroles(pool, guild_id, for_bots=True)
        except Exception as e:
            logger.warning("[Messages] čtení staré tabulky autorolí selhalo: %s", e)
            return False

        patch = merge_legacy_autoroles(
            service.section("messages"), legacy_human=human, legacy_bot=bots
        )
        if patch is None:
            return False

        ok = await service.patch_section("messages", {"autorole": patch}, updated_by="bot:migrace")
        if not ok:
            logger.warning(
                "[Messages] migraci autorolí se nepodařilo zapsat, stará tabulka zůstává "
                "(zkusí se při dalším startu)"
            )
            return False

        try:
            await OnboardingExtrasQueries.set_autoroles(pool, guild_id, [])
            await OnboardingExtrasQueries.set_autoroles(pool, guild_id, [], for_bots=True)
        except Exception as e:
            # The configuration is already correct; an uncleared table only means
            # the migration repeats next time — and the union is idempotent.
            logger.warning("[Messages] starou tabulku autorolí se nepodařilo vyprázdnit: %s", e)

        self._refresh()
        logger.warning(
            "[Messages] automatické role sjednoceny do konfigurace: %d pro lidi, %d pro boty "
            "(dřív se rozdávaly ze dvou nezávislých seznamů)",
            len(patch.get("role_ids") or []),
            len(patch.get("bot_role_ids") or []),
        )
        return True

    # ------------------------------------------------------------------ #
    # Shared sending
    # ------------------------------------------------------------------ #

    async def _resolve_channel(self, channel_id: Any) -> Any:
        """Channel by id, or None. Never raises."""
        try:
            channel_id = int(channel_id)
        except (TypeError, ValueError):
            return None
        if channel_id <= 0:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def send_payload(
        self,
        channel: Any,
        payload: Any,
        *,
        where: str,
        values: dict[str, str] | None = None,
        prefix: str | None = None,
    ) -> tuple[discord.Message | None, str | None, bool]:
        """
        Validate the payload, substitute variables and send.

        Returns ``(message, error, error_is_permanent)``. The third element matters
        for scheduled messages: a broken payload will not fix itself, so retrying
        the schedule makes no sense, whereas a Discord outage passes in five minutes.

        The order is mandatory: validate -> substitute -> send. The other way round,
        Discord limits would be counted against "{server}" instead of the server
        name; see the comment at :func:`bot.utils.variables.render_spec`.
        """
        spec, errors = validate_message_payload(payload, where=where)
        if spec is None:
            return None, describe_errors(errors), True
        spec = render_spec(spec, values)
        kwargs = message_kwargs(spec)
        if prefix:
            kwargs["content"] = f"{prefix}\n{kwargs['content']}" if kwargs["content"] else prefix
        if not kwargs["content"] and kwargs["embed"] is None:
            return None, "zpráva by byla prázdná", True
        try:
            if refuse_and_log(
                getattr(channel, "id", None), getattr(self.bot, "config", None), kdo="Zprávy z webu"
            ):
                # Callers unpack a 3-tuple; a configured honeypot never fixes itself.
                return None, "kanál je chráněný, bot do něj nepíše", True
            message = await channel.send(allowed_mentions=_MENTIONS, **kwargs)
        except discord.Forbidden:
            return None, f"chybí oprávnění psát do kanálu {getattr(channel, 'id', '?')}", False
        except discord.HTTPException as e:
            return None, f"Discord zprávu odmítl: {e.status} {e.text or e}"[:500], False
        return message, None, False

    def _member_values(
        self, member: discord.abc.User, guild: discord.Guild | None
    ) -> dict[str, str]:
        """
        Variable context for a message about a specific person.

        `{role}` here is their highest real role (§6). A newcomer who so far has
        only `@everyone` has none — in that case the value is NOT substituted and
        the token stays literal. An empty string would turn "Vítej mezi {role}"
        into a sentence without an end and nobody would see where it broke.
        """
        return build_context(
            user=getattr(member, "mention", str(member)),
            server=guild.name if guild else None,
            member_count=(guild.member_count if guild else None),
            role=highest_role_name(getattr(member, "roles", None)),
        )

    # ------------------------------------------------------------------ #
    # Welcome and goodbye
    # ------------------------------------------------------------------ #

    def welcome_active(self) -> bool:
        """Should the custom welcome override the AI poem from ``welcome_cog``?"""
        w = self.cfg["welcome"]
        return bool(w["enabled"] and w["channel_id"] and w["replaces_poem"])

    def goodbye_active(self) -> bool:
        g = self.cfg["goodbye"]
        return bool(g["enabled"] and g["channel_id"] and g["replaces_poem"])

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        self._refresh()
        await self._maybe_greet(member, "welcome")
        await self._maybe_autorole_on_join(member)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        self._refresh()
        await self._maybe_greet(member, "goodbye")

    async def _maybe_greet(self, member: discord.Member, kind: str) -> None:
        cfg = self.cfg[kind]
        if not cfg["enabled"] or member.bot:
            return
        channel = await self._resolve_channel(cfg["channel_id"])
        if channel is None:
            logger.warning("[Messages] %s: kanál %s není dostupný", kind, cfg["channel_id"])
            return

        values = self._member_values(member, member.guild)
        prefix = member.mention if kind == "welcome" and cfg.get("ping_user") else None
        _, error, _fatal = await self.send_payload(
            channel,
            cfg["payload"],
            where=f"msg-{kind}",
            values=values,
            prefix=prefix,
        )
        if error:
            self.failed += 1
            logger.warning("[Messages] %s se neodeslalo: %s", kind, error)
            return
        self.sent += 1

        if kind == "welcome" and cfg.get("dm"):
            # Closed DMs are a normal state, not an error — nobody needs to know.
            with contextlib.suppress(discord.HTTPException):
                await self.send_payload(
                    member, cfg["payload"], where="msg-welcome-dm", values=values
                )

    # ------------------------------------------------------------------ #
    # Automatic roles
    # ------------------------------------------------------------------ #

    def _verified_role_ids(self, guild: discord.Guild) -> set[int]:
        """
        Roles that mean "verified person".

        When the list from the web is empty, the roles the bot itself assigns
        after CAS verification are used (student / teacher / erasmus / alumni).
        The web thus does not have to copy four ids to enable "only after
        verification".
        """
        explicit = set(self.cfg["autorole"]["verified_role_ids"])
        if explicit:
            return explicit
        config = getattr(self.bot, "config", None)
        out: set[int] = set()
        for attr in (
            "student_role_id",
            "teacher_role_id",
            "erasmus_role_id",
            "absolvent_role_id",
        ):
            rid = getattr(config, attr, 0) or 0
            if rid:
                out.add(int(rid))
        return out

    def autorole_ids_for(self, member: Any) -> list[int]:
        """
        Which roles this newcomer gets — the only place where this is decided.

        Humans get ``role_ids``, bots get ``bot_role_ids``. ``skip_bots`` (default
        true) means a bot gets nothing even if the bot list is full — it is a
        master switch, not a list filter.
        """
        cfg = self.cfg["autorole"]
        if getattr(member, "bot", False):
            return [] if cfg["skip_bots"] else list(cfg["bot_role_ids"])
        return list(cfg["role_ids"])

    async def _grant_autoroles(
        self, member: discord.Member, reason: str, role_ids: list[int] | None = None
    ) -> None:
        cfg = self.cfg["autorole"]
        role_ids = self.autorole_ids_for(member) if role_ids is None else role_ids
        if not role_ids:
            return
        if cfg["delay_sec"]:
            await asyncio.sleep(min(int(cfg["delay_sec"]), 3600))
            # The person may have left meanwhile; `guild.get_member` is a cheap check.
            if member.guild.get_member(member.id) is None:
                return

        me = member.guild.me
        held = {r.id for r in member.roles}
        roles: list[discord.Role] = []
        for rid in role_ids:
            role = member.guild.get_role(int(rid))
            if role is None or role.is_default() or role.managed or role.id in held:
                continue
            if me is not None and role >= me.top_role:
                logger.warning("[Messages] autorole %s je výš než bot, přeskakuji", role.id)
                continue
            roles.append(role)
        if not roles:
            return
        try:
            await member.add_roles(*roles, reason=reason)
        except discord.Forbidden:
            logger.warning("[Messages] chybí oprávnění přidělit autorole na %s", member.guild.id)
        except discord.HTTPException as e:
            logger.warning("[Messages] autorole selhaly: %s", e)

    async def _maybe_autorole_on_join(self, member: discord.Member) -> None:
        cfg = self.cfg["autorole"]
        if not cfg["enabled"]:
            return
        if cfg["verified_only"] and not member.bot:
            # "Only after verification" applies to humans; a bot never verifies,
            # so this option would deny it the role forever.
            return
        await self._grant_autoroles(member, "Automatická role při vstupu (nastaveno z webu)")

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """The "only after verification" variant: roles are added on gaining a verified role."""
        self._refresh()
        cfg = self.cfg["autorole"]
        if not cfg["enabled"] or not cfg["verified_only"]:
            return
        if after.bot and cfg["skip_bots"]:
            return
        gained = {r.id for r in after.roles} - {r.id for r in before.roles}
        if not gained or not (gained & self._verified_role_ids(after.guild)):
            return
        await self._grant_autoroles(after, "Automatická role po ověření (nastaveno z webu)")

    # ------------------------------------------------------------------ #
    # Keywords
    # ------------------------------------------------------------------ #

    def _cooldown_ok(self, rule_id: str, channel_id: int, cooldown: int, now: float) -> bool:
        if cooldown <= 0:
            return True
        key = (rule_id, channel_id)
        # The sentinel must be None, not 0.0. `now` is `time.monotonic()`, whose
        # origin is arbitrary — on Linux it is the time since the machine booted.
        # Shortly after boot `now` is therefore smaller than the cooldown and
        # `now - 0.0 < cooldown` is True even for a rule that has never fired: for
        # the first 60 s after the host starts the bot would silently swallow all
        # commands. (Discovered 2026-08-02 on a freshly booted CI runner.)
        last = self._kw_cooldown.get(key)
        if last is not None and now - last < cooldown:
            return False
        self._kw_cooldown[key] = now
        # The dict is bounded by rules times channels; if it grows anyway, drop
        # the oldest half so it does not hold memory forever.
        if len(self._kw_cooldown) > 5000:
            stale = sorted(self._kw_cooldown.items(), key=lambda kv: kv[1])[:2500]
            for old_key, _ in stale:
                self._kw_cooldown.pop(old_key, None)
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        self._refresh()
        me = getattr(self.bot, "user", None)
        if message.guild is None or (me is not None and message.author.id == me.id):
            return

        # Commands BEFORE keywords: "!wifi heslo" is a deliberate invocation and
        # must not be overridden by a rule that happens to match the word "wifi".
        if await self._maybe_command(message):
            return

        if not self.cfg["keywords"]["enabled"] or not self._rules:
            return

        channel_id = message.channel.id
        now = time.monotonic()
        for rule in self._rules:
            if not rule_applies(rule, channel_id=channel_id, author_is_bot=message.author.bot):
                continue
            if not rule_matches(rule, message.content or ""):
                continue
            if not self._cooldown_ok(rule["id"], channel_id, rule["cooldown_sec"], now):
                continue
            await self._run_rule(rule, message)
            # One message triggers at most ONE rule. Three rules matching the
            # same sentence would otherwise look like a spamming bot.
            break

    # ------------------------------------------------------------------ #
    # Custom commands
    # ------------------------------------------------------------------ #

    async def _maybe_command(self, message: discord.Message) -> bool:
        """
        Try to read the message as a custom command. True = the message is handled
        (even a throttled command — keywords have nothing more to do with it).
        """
        cfg = self.cfg["commands"]
        if not cfg["enabled"] or not self._cmds:
            return False
        parsed = parse_command_invocation(message.content, cfg["prefix"])
        if parsed is None:
            return False
        name, args = parsed
        rule = self._cmds.get(name)
        if rule is None:
            # Someone else's prefix command (another bot, a typo). Not ours —
            # keywords may still run on it, hence False.
            return False
        if not rule_applies(rule, channel_id=message.channel.id, author_is_bot=message.author.bot):
            return False
        if not self._cooldown_ok(
            f"cmd:{rule['id']}", message.channel.id, rule["cooldown_sec"], time.monotonic()
        ):
            return True
        await self._run_command(rule, message, args)
        return True

    async def _run_command(self, rule: dict[str, Any], message: discord.Message, args: str) -> None:
        values = self._member_values(message.author, message.guild)
        if args:
            # `{args}` = the rest of the message after the command name. Without
            # arguments NOTHING is substituted and the token stays literal — a
            # visible hint that the command expected something (same policy as
            # the other variables).
            values = {**values, "args": args}
        spec = render_spec(rule["reply"], values)
        kwargs = message_kwargs(spec)

        if rule["delete_invocation"]:
            with contextlib.suppress(discord.HTTPException):
                await message.delete()

        target = message.author if rule["dm"] else message.channel
        try:
            await target.send(allowed_mentions=_MENTIONS, **kwargs)
            self.sent += 1
        except discord.Forbidden:
            # Normal for DMs (closed messages); in a channel, a missing permission.
            self.failed += 1
            logger.warning("[Messages] příkaz %s: nemám kam odpovědět (Forbidden)", rule["id"])
        except discord.HTTPException as e:
            self.failed += 1
            logger.warning("[Messages] příkaz %s selhal: %s", rule["id"], e)

    async def _run_rule(self, rule: dict[str, Any], message: discord.Message) -> None:
        if rule.get("reaction"):
            with contextlib.suppress(discord.HTTPException, TypeError, ValueError):
                await message.add_reaction(rule["reaction"])
        if rule.get("delete_message"):
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
        if rule.get("reply"):
            values = self._member_values(message.author, message.guild)
            spec = render_spec(rule["reply"], values)
            kwargs = message_kwargs(spec)
            try:
                await message.channel.send(allowed_mentions=_MENTIONS, **kwargs)
                self.sent += 1
            except discord.HTTPException as e:
                self.failed += 1
                logger.warning("[Messages] odpověď pravidla %s selhala: %s", rule["id"], e)

    # ------------------------------------------------------------------ #
    # Scheduled and recurring messages
    # ------------------------------------------------------------------ #

    async def _loop(self) -> None:
        """Never dies: every iteration is wrapped, cancellation propagates."""
        while True:
            try:
                await asyncio.sleep(SCHEDULE_INTERVAL_S)
                await self.process_due()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[Messages] smyčka plánovaných zpráv selhala (ignoruji): %s", e)

    async def process_due(self) -> int:
        """One pass over due schedules. Returns how many were sent."""
        pool = database_service.pool
        if pool is None:
            return 0
        rows = await ScheduledMessagesQueries.fetch_active(pool, limit=SCHEDULE_BATCH)
        now = datetime.now(UTC)
        sent = 0
        for row in rows:
            try:
                if await self.handle_scheduled(row, now):
                    sent += 1
            except Exception as e:  # pragma: no cover - defensive
                logger.warning("[Messages] plán %s spadl: %s", row.get("id"), e)
        return sent

    async def handle_scheduled(self, row: dict[str, Any], now: datetime) -> bool:
        """
        One `scheduled_messages` row. Returns True when something was actually sent.

        Three states that must not be confused:
          * `next_run_at IS NULL` — the web changed the schedule, it needs recomputing.
            Nothing is sent in THIS pass (except a one-off message whose time has
            already passed) — otherwise saving a schedule would also send it.
          * time in the future — nothing, it is just recorded.
          * time in the past — it is sent.
        """
        pool = database_service.pool
        row_id = int(row["id"])
        kind = str(row.get("schedule_kind") or "once")

        if is_stale_once(
            kind=kind, run_at=row.get("run_at"), last_run_at=row.get("last_run_at"), now=now
        ):
            await ScheduledMessagesQueries.mark_failed(
                pool,
                row_id,
                "Termín jednorázové zprávy uplynul o víc než 24 hodin, plán jsem vypnul. "
                "Nastav nový čas a zapni ho znovu.",
                next_run_at=None,
                disable=True,
            )
            return False

        planned, error = plan_next_run(
            kind=kind,
            now=now,
            run_at=row.get("run_at"),
            cron_expr=row.get("cron_expr"),
            interval_min=row.get("interval_min"),
            last_run_at=row.get("last_run_at"),
        )
        if error:
            # An impossible schedule is disabled, not retried. The error is in
            # Czech and the web shows it next to the row.
            await ScheduledMessagesQueries.mark_failed(
                pool, row_id, error, next_run_at=None, disable=True
            )
            return False

        due_at = row.get("next_run_at")
        if due_at is None:
            await ScheduledMessagesQueries.set_next_run(pool, row_id, planned)
            # A one-off message with a past time (within tolerance) is sent right
            # away; the others wait for the computed time.
            if planned is None or planned > now:
                return False
            due_at = planned
        if due_at > now:
            return False

        channel = await self._resolve_channel(row.get("channel_id"))
        if channel is None:
            await ScheduledMessagesQueries.mark_failed(
                pool,
                row_id,
                f"Kanál {row.get('channel_id')} neexistuje nebo do něj bot nevidí.",
                next_run_at=planned,
            )
            return False

        guild = getattr(channel, "guild", None)
        values = build_context(
            server=getattr(guild, "name", None),
            member_count=getattr(guild, "member_count", None),
        )
        _, send_error, fatal = await self.send_payload(
            channel, row.get("payload"), where=f"sched-{row_id}", values=values
        )
        if send_error:
            self.failed += 1
            # A broken payload will not fix itself -> the schedule is disabled.
            # Failures on Discord's side (outage, permissions) are only recorded
            # and retried next time.
            await ScheduledMessagesQueries.mark_failed(
                pool, row_id, send_error, next_run_at=None if fatal else planned, disable=fatal
            )
            return False

        after, next_error = plan_next_run(
            kind=kind,
            now=now,
            run_at=row.get("run_at"),
            cron_expr=row.get("cron_expr"),
            interval_min=row.get("interval_min"),
            # Anchor on the slot that was due, not on the (up to 30 s later) poll
            # time, so a recurring message does not drift by a poll per send.
            last_run_at=due_at,
        )
        await ScheduledMessagesQueries.mark_sent(
            pool,
            row_id,
            sent_at=now,
            next_run_at=None if next_error else after,
            disable=(kind == "once"),
        )
        self.sent += 1
        return True

    # ------------------------------------------------------------------ #

    def stats(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "failed": self.failed,
            "keyword_rules": len(self._rules),
            "keyword_problems": len(self._rule_problems),
            "command_rules": len(self._cmds),
            "command_problems": len(self._cmd_problems),
            "welcome": bool(self.cfg["welcome"]["enabled"]),
            "goodbye": bool(self.cfg["goodbye"]["enabled"]),
            "autorole": bool(self.cfg["autorole"]["enabled"]),
            "commands": bool(self.cfg["commands"]["enabled"]),
        }


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MessagesCog(bot))
