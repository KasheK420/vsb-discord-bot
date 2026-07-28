# bot/cogs/bot_actions_cog.py
#
# Consumer of `bot_actions` — the web's control channel
# (docs/2026-07-28-kontrakt-ovladani.md).
#
# Why this cog exists at all
# --------------------------
# Until now the web could only look. Every moderation button linked back to a
# slash command, which meant a moderator had to leave the panel, find the user
# on Discord and retype the reason. This cog is the other half: the web writes a
# row, the bot performs it and writes back what happened.
#
# What is deliberately NOT here
# -----------------------------
# No new moderation logic. Every kind routes into the code the slash commands
# already use — ``validate_mod_target`` for the target guards,
# ``is_role_assignable`` for roles, ``IPBanService.ban`` (which is what pushes
# the Cloudflare rule), ``SmartModerationService.clear_user_warnings``,
# ``HoneypotQueries.reset_user``, ``BotConfigService.reload``,
# ``WebPanelsCog.restore_views``. A second implementation of any of those would
# drift, and the drift would only show up as "the web bans differently".
#
# The same reasoning applies to the admin log: every finished row is announced
# through the SAME embed logger service the slash commands use
# (``admin.py::_mod_log``), so a moderator watching Discord sees browser-issued
# actions and slash-issued actions side by side, in the same thread. See
# :meth:`BotActionsCog.announce`.
#
# Failure policy: a bad row is DATA, not an exception. It becomes ``refused``
# (the bot declined) or ``failed`` (something broke), always with
# ``finished_at`` set, so no row is ever retried forever and the loop cannot
# die. Fixing a failed action means enqueueing a NEW row.
from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord.ext import commands

from bot.cogs.self_roles_cog import is_role_assignable
from bot.database.database_service import database_service
from bot.database.queries.bot_actions_queries import BotActionsQueries
from bot.database.queries.honeypot_queries import HoneypotQueries
from bot.utils.bot_actions import (
    ActionOutcome,
    audit_reason,
    classify_http_status,
    done,
    failed,
    hierarchy_refusal,
    kind_label,
    noop,
    parse_channel_id,
    parse_delete_days,
    parse_hours,
    parse_ip,
    parse_minutes,
    parse_note,
    parse_role_id,
    precheck,
    refused,
    requires_target,
    web_log_entry,
)
from bot.utils.nudge import wait_for_nudge

logger = logging.getLogger(__name__)

LOOP_INTERVAL_S = 5.0
BATCH_LIMIT = 10
CLEANUP_INTERVAL_S = 24 * 60 * 60


class BotActionsCog(commands.Cog):
    """Polls ``bot_actions`` every 5 s (or on a nudge) and carries rows out."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._task: asyncio.Task | None = None
        self._last_cleanup = 0.0
        self.processed = 0
        self.refused_count = 0
        self.failed_count = 0
        self.stale_closed = 0

    # ----------------------------------------------------------------- #
    # Lifecycle
    # ----------------------------------------------------------------- #

    async def cog_load(self):
        try:
            await BotActionsQueries.ensure_schema(database_service.pool)
        except Exception as e:
            logger.error("[BotActions] ensure_schema failed (non-fatal): %s", e)
        try:
            self.stale_closed = await BotActionsQueries.fail_stale_pending(database_service.pool)
            if self.stale_closed:
                logger.warning(
                    "[BotActions] %d požadavků z doby výpadku uzavřeno jako failed",
                    self.stale_closed,
                )
        except Exception as e:
            logger.error("[BotActions] closing stale pending rows failed: %s", e)
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="bot-actions-queue")

    async def cog_unload(self):
        if self._task:
            self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        """Never dies: every iteration is wrapped, cancellation propagates."""
        while True:
            try:
                await wait_for_nudge("actions", LOOP_INTERVAL_S)
                await self.process_once()
                await self._maybe_cleanup()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[BotActions] loop iteration failed (ignored): %s", e)

    async def _maybe_cleanup(self) -> None:
        """Drop rows past the 180-day retention window, about once a day."""
        now = time.monotonic()
        if self._last_cleanup and now - self._last_cleanup < CLEANUP_INTERVAL_S:
            return
        self._last_cleanup = now
        try:
            removed = await BotActionsQueries.purge_old(database_service.pool)
            if removed:
                logger.info("[BotActions] úklid: %d starých řádků smazáno", removed)
        except Exception as e:
            logger.warning("[BotActions] retention cleanup failed: %s", e)

    # ----------------------------------------------------------------- #
    # Queue processing
    # ----------------------------------------------------------------- #

    async def process_once(self, *, limit: int = BATCH_LIMIT) -> int:
        """Handle one batch of pending requests. Returns how many were closed."""
        pool = database_service.pool
        if pool is None:
            return 0
        rows = await BotActionsQueries.fetch_pending(pool, limit=limit)
        handled = 0
        for row in rows:
            row_id = int(row["id"])
            try:
                await BotActionsQueries.mark_started(pool, row_id)
            except Exception as e:
                # Cannot even claim the row — the DB is broken, stop the batch
                # rather than executing bans we may not be able to record.
                logger.warning("[BotActions] cannot claim row %s: %s", row_id, e)
                break
            try:
                outcome = await self.execute(row)
            except Exception as e:  # pragma: no cover - defensive
                outcome = failed(f"{type(e).__name__}: {e}")
                logger.warning("[BotActions] row %s raised: %s", row_id, e)
            try:
                await BotActionsQueries.finish(
                    pool,
                    row_id,
                    status=outcome.status,
                    error=outcome.error,
                    result=outcome.result,
                )
            except Exception as e:
                # The action already happened; only the bookkeeping failed. The
                # row stays pending and MAY be re-attempted, which is why every
                # handler is written to be idempotent.
                logger.warning("[BotActions] cannot close row %s: %s", row_id, e)
                continue
            self._count(outcome)
            # Až po úspěšném uzavření řádku: kdyby se logovalo dřív, řádek, který
            # se nepodařilo uzavřít, by se provedl znovu a v admin kanálu by byl
            # dvakrát. Selhání logování naopak nesmí sáhnout na stav řádku.
            await self.announce(row, outcome)
            handled += 1
        return handled

    def _count(self, outcome: ActionOutcome) -> None:
        if outcome.status == "done":
            self.processed += 1
        elif outcome.status == "refused":
            self.refused_count += 1
        else:
            self.failed_count += 1

    # ----------------------------------------------------------------- #
    # Execution
    # ----------------------------------------------------------------- #

    async def execute(self, row: dict[str, Any]) -> ActionOutcome:
        """
        Carry out one row. Never raises for anything the web can cause.

        The Discord-independent guards run first (unknown kind, missing target,
        self/bot target, shadow mode), then the target is resolved and the role
        hierarchy is checked, then the kind's own handler runs.
        """
        kind = str(row.get("kind") or "").strip().lower()
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        target_id = row.get("target_id")
        requested_by = row.get("requested_by")

        blocked = precheck(
            kind,
            target_id=target_id,
            requested_by=requested_by,
            bot_id=self._bot_id(),
            dry_run=self._dry_run(),
        )
        if blocked is not None:
            return blocked

        guild = self._guild()
        if guild is None and requires_target(kind):
            return failed("Bot zatím nevidí server (guild), akci nelze provést.")

        requester_name = await self._requester_name(guild, requested_by)
        reason = audit_reason(row.get("reason"), requester_name)

        handler = getattr(self, f"_do_{kind}", None)
        if handler is None:  # pragma: no cover - KIND_SET keeps this unreachable
            return refused(f"Druh {kind!r} zatím není implementovaný.")

        try:
            return await handler(
                guild=guild,
                target_id=int(target_id) if target_id else None,
                payload=payload,
                reason=reason,
                requested_by=int(requested_by) if requested_by else 0,
                requester_name=requester_name,
            )
        except discord.Forbidden as e:
            return refused(f"Bot nemá na Discordu oprávnění pro „{kind_label(kind)}“: {e}")
        except discord.HTTPException as e:
            message = f"Discord odmítl akci: {getattr(e, 'status', '?')} {e.text or e}"
            return ActionOutcome(classify_http_status(getattr(e, "status", None)), message[:1000])

    # ----------------------------------------------------------------- #
    # Shared resolution helpers
    # ----------------------------------------------------------------- #

    def _bot_id(self) -> int:
        user = getattr(self.bot, "user", None)
        try:
            return int(getattr(user, "id", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def _guild(self) -> discord.Guild | None:
        guild_id = 0
        try:
            guild_id = int(getattr(getattr(self.bot, "config", None), "guild_id", 0) or 0)
        except (TypeError, ValueError):
            guild_id = 0
        guild = self.bot.get_guild(guild_id) if guild_id else None
        if guild is None:
            guilds = getattr(self.bot, "guilds", None) or []
            guild = guilds[0] if guilds else None
        return guild

    def _dry_run(self) -> bool:
        """
        Shadow mode as the moderation service sees it.

        Read through the public status accessor so the web and the bot can never
        disagree about whether shadow mode is on. A missing service means the
        moderation engine is not running at all, which is not shadow mode.
        """
        try:
            from bot.services.service_loader import get_moderation

            moderation = get_moderation()
            if moderation is None:
                return False
            return bool(moderation.get_runtime_status().get("dry_run_effective", False))
        except Exception as e:
            logger.debug("[BotActions] dry-run probe failed: %s", e)
            return False

    async def _requester_name(self, guild: discord.Guild | None, requested_by: Any) -> str:
        """Human name for the audit reason; the id is the fallback."""
        try:
            user_id = int(requested_by or 0)
        except (TypeError, ValueError):
            return "web"
        if not user_id:
            return "web"
        member = guild.get_member(user_id) if guild else None
        if member is not None:
            return member.display_name
        user = self.bot.get_user(user_id)
        if user is not None:
            return getattr(user, "display_name", None) or str(user)
        return str(user_id)

    async def _member(
        self, guild: discord.Guild, user_id: int
    ) -> tuple[discord.Member | None, ActionOutcome | None]:
        """Resolve a member, or the refusal explaining why we cannot."""
        member = guild.get_member(user_id)
        if member is not None:
            return member, None
        try:
            member = await guild.fetch_member(user_id)
        except discord.NotFound:
            return None, refused("Uživatel na serveru není (možná už odešel).")
        except discord.Forbidden:
            return None, refused("Bot nemá oprávnění načíst tohoto uživatele.")
        except discord.HTTPException as e:
            return None, ActionOutcome(
                classify_http_status(getattr(e, "status", None)),
                f"Uživatele se nepodařilo načíst: {e}"[:1000],
            )
        return member, None

    def _hierarchy(self, guild: discord.Guild, member: discord.Member) -> ActionOutcome | None:
        """Contract rule 1, applied to a resolved pair of members."""
        me = getattr(guild, "me", None)
        problem = hierarchy_refusal(
            target_top_role=getattr(getattr(member, "top_role", None), "position", None),
            bot_top_role=getattr(getattr(me, "top_role", None), "position", None),
        )
        return refused(problem) if problem else None

    async def _record_shame(self, user_id: int, kind: str, reason: str, moderator_id: int) -> None:
        """
        Mirror the action into the same audit tables the slash commands use.

        Best effort: the punishment already happened, so a failed audit write
        must not turn a successful action into a failed row.
        """
        try:
            from bot.database.queries.shame_queries import ShameQueries

            await ShameQueries.add_event(
                database_service.pool,
                user_id=int(user_id),
                kind=kind,
                reason=reason[:500],
                moderator_id=int(moderator_id) or None,
            )
        except Exception as e:
            logger.debug("[BotActions] shame audit write failed: %s", e)

    async def announce(self, row: dict[str, Any], outcome: ActionOutcome) -> None:
        """
        Mirror a finished row into the admin log channel.

        Why this exists
        ---------------
        The slash commands emit a moderation embed (``admin.py::_mod_log``);
        the web did not, so anybody watching Discord saw half the moderation.
        This sends the SAME shape to the SAME service (and therefore the same
        thread), with the source and the queue row id added on top.

        Refusals are announced too. A refusal is an answer, not silence: "the
        bot declined because the target outranks it" is exactly the thing an
        admin needs to see, and the row alone would never tell them.

        Best effort in the strongest sense: the action is already done and the
        row is already closed, so no failure here may change either. It cannot
        raise — :meth:`process_once` would otherwise abandon the batch over a
        rate-limited log message.
        """
        embed_logger = getattr(self.bot, "embed_logger", None)
        if embed_logger is None:
            return
        try:
            guild = self._guild()
            entry = web_log_entry(
                row_id=row.get("id"),
                kind=row.get("kind"),
                status=outcome.status,
                target_id=row.get("target_id"),
                requested_by=row.get("requested_by"),
                requester_name=await self._requester_name(guild, row.get("requested_by")),
                # The raw reason, not the audit-log one: "web: … (jméno)" would
                # duplicate the Zdroj/Moderátor fields sitting right next to it.
                reason=row.get("reason"),
                error=outcome.error,
                result=outcome.result,
            )
            from bot.services.logging_service import LogLevel

            await embed_logger.log_custom(
                service=entry["service"],
                title=entry["title"],
                description=entry["description"],
                level=LogLevel[entry["level"]],
                fields=entry["fields"],
            )
        except Exception as e:
            logger.warning(
                "[BotActions] admin log for row %s failed (action stands): %s",
                row.get("id"),
                e,
            )

    # ----------------------------------------------------------------- #
    # Handlers — one per kind
    # ----------------------------------------------------------------- #

    async def _do_timeout(self, *, guild, target_id, payload, reason, requested_by, **_):
        member, problem = await self._member(guild, target_id)
        if problem:
            return problem
        problem = self._hierarchy(guild, member)
        if problem:
            return problem
        minutes = parse_minutes(payload)
        until = datetime.now(UTC) + timedelta(minutes=minutes)
        await member.timeout(until, reason=reason)
        await self._record_shame(target_id, "timeout", reason, requested_by)
        return done(minutes=minutes, until=until.isoformat())

    async def _do_untimeout(self, *, guild, target_id, reason, **_):
        member, problem = await self._member(guild, target_id)
        if problem:
            return problem
        problem = self._hierarchy(guild, member)
        if problem:
            return problem
        if not _is_timed_out(member):
            # Contract rule 6 — repeating this must not be an error.
            return noop(reason="uživatel umlčený nebyl")
        await member.timeout(None, reason=reason)
        return done(untimed_out=True)

    async def _do_kick(self, *, guild, target_id, reason, requested_by, **_):
        member, problem = await self._member(guild, target_id)
        if problem:
            return problem
        problem = self._hierarchy(guild, member)
        if problem:
            return problem
        await member.kick(reason=reason)
        await self._record_shame(target_id, "kick", reason, requested_by)
        return done(kicked=True)

    async def _do_ban(self, *, guild, target_id, payload, reason, requested_by, **_):
        # A ban may target somebody who already left, so membership is optional;
        # the hierarchy guard only applies when the target IS a member.
        member = guild.get_member(target_id)
        if member is not None:
            problem = self._hierarchy(guild, member)
            if problem:
                return problem
        if await self._is_banned(guild, target_id):
            return noop(reason="uživatel už zabanovaný je")
        delete_days = parse_delete_days(payload)
        await guild.ban(
            discord.Object(id=target_id), reason=reason, delete_message_days=delete_days
        )
        await self._record_shame(target_id, "ban", reason, requested_by)
        return done(banned=True, delete_days=delete_days)

    async def _do_unban(self, *, guild, target_id, reason, **_):
        try:
            await guild.unban(discord.Object(id=target_id), reason=reason)
        except discord.NotFound:
            # Contract rule 6: unbanning somebody who is not banned is success.
            return noop(reason="uživatel zabanovaný nebyl")
        return done(unbanned=True)

    async def _do_role_add(self, *, guild, target_id, payload, reason, **_):
        member, problem = await self._member(guild, target_id)
        if problem:
            return problem
        role, problem = self._role(guild, payload)
        if problem:
            return problem
        if any(r.id == role.id for r in member.roles):
            return noop(reason="roli už má", role_id=str(role.id))
        await member.add_roles(role, reason=reason)
        return done(role_id=str(role.id), role_name=role.name)

    async def _do_role_remove(self, *, guild, target_id, payload, reason, **_):
        member, problem = await self._member(guild, target_id)
        if problem:
            return problem
        role, problem = self._role(guild, payload)
        if problem:
            return problem
        if not any(r.id == role.id for r in member.roles):
            return noop(reason="roli nemá", role_id=str(role.id))
        await member.remove_roles(role, reason=reason)
        return done(role_id=str(role.id), role_name=role.name)

    async def _do_message_delete(self, *, guild, target_id, payload, reason, **_):
        channel_id = parse_channel_id(payload)
        if not channel_id:
            return refused("Smazání zprávy vyžaduje v payloadu channel_id.")
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.NotFound:
                return refused(f"Kanál {channel_id} neexistuje.")
            except discord.Forbidden:
                return refused(f"Bot do kanálu {channel_id} nevidí.")
        if not isinstance(channel, discord.abc.Messageable):
            return refused(f"Kanál {channel_id} není textový.")
        try:
            message = await channel.fetch_message(target_id)
        except discord.NotFound:
            return noop(reason="zpráva už neexistuje")
        try:
            await message.delete()
        except discord.NotFound:
            return noop(reason="zpráva už neexistuje")
        logger.info("[BotActions] zpráva %s smazána (%s)", target_id, reason)
        return done(deleted=True, channel_id=str(channel_id))

    async def _do_warning_reset(self, *, target_id, **_):
        from bot.services.service_loader import get_moderation

        moderation = get_moderation()
        if moderation is None:
            return failed("Moderační služba neběží, čítač nelze vynulovat.")
        before = 0
        try:
            before = int(moderation.warning_count(str(target_id)))
        except Exception:
            before = 0
        await moderation.clear_user_warnings(str(target_id))
        return done(cleared=True, previous_count=before) if before else noop(cleared=True)

    async def _do_honeypot_reset(self, *, guild, target_id, **_):
        removed = await HoneypotQueries.reset_user(
            database_service.pool, guild_id=int(guild.id), user_id=int(target_id)
        )
        return done(cleared=True) if removed else noop(reason="čítač pastí byl prázdný")

    async def _do_ip_ban(self, *, payload, reason, requester_name, **_):
        service, problem = self._ip_service()
        if problem:
            return problem
        ip = parse_ip(payload)
        if ip is None:
            return refused("V payloadu chybí platná IP adresa nebo rozsah (klíč `ip`).")
        from bot.services.ip_ban_service import is_bannable

        if not is_bannable(ip):
            return refused(f"`{ip}` je privátní nebo vyhrazená adresa — bot ji nebanuje.")
        if service.is_banned(ip):
            return noop(reason="IP už na banlistu je", ip=ip)
        hours = parse_hours(payload)
        note = parse_note(payload, reason)
        # Same call the /ipban slash command makes, so the Cloudflare rule is
        # created by exactly one code path.
        ok, message = await service.ban(
            ip,
            reason=note,
            added_by=f"web:{requester_name}"[:100],
            duration=timedelta(hours=hours) if hours else None,
        )
        if not ok:
            return refused(message)
        return done(ip=ip, hours=hours, message=message)

    async def _do_ip_unban(self, *, payload, **_):
        service, problem = self._ip_service()
        if problem:
            return problem
        ip = parse_ip(payload)
        if ip is None:
            return refused("V payloadu chybí platná IP adresa nebo rozsah (klíč `ip`).")
        ok, message = await service.unban(ip)
        # unban() only reports False when there was no row — the desired end
        # state either way, so this is success, not a failure.
        return done(ip=ip, message=message) if ok else noop(ip=ip, reason=message)

    async def _do_reload_config(self, **_):
        from bot.services.bot_config_service import get_config_service

        service = get_config_service()
        if service is None:
            return failed("Konfigurační služba neběží.")
        await service.reload(force=True)
        return done(version=str(service.effective.get("version", "?")), reloads=service.reloads)

    async def _do_resync_panels(self, **_):
        cog = self.bot.get_cog("WebPanelsCog")
        if cog is None:
            return failed("WebPanelsCog není načtený, panely nelze obnovit.")
        restored = await cog.restore_views()
        return done(restored=int(restored))

    # ----------------------------------------------------------------- #
    # Small helpers used by the handlers
    # ----------------------------------------------------------------- #

    def _role(self, guild: discord.Guild, payload: dict) -> tuple[Any, ActionOutcome | None]:
        role_id = parse_role_id(payload)
        if not role_id:
            return None, refused("V payloadu chybí platné `role_id`.")
        role = guild.get_role(role_id)
        if role is None:
            return None, refused(f"Role {role_id} na serveru neexistuje.")
        me = getattr(guild, "me", None)
        bot_top = getattr(getattr(me, "top_role", None), "position", 0) or 0
        # The same assignability rule the role panels use, so the web cannot ask
        # for something a button would have skipped.
        if not is_role_assignable(
            role_managed=bool(role.managed),
            role_is_default=bool(role.is_default()),
            role_position=int(role.position),
            bot_top_position=int(bot_top),
        ):
            return None, refused(
                f"Roli **{role.name}** bot spravovat nemůže "
                "(je spravovaná Discordem, je @everyone, nebo je výš než bot)."
            )
        return role, None

    def _ip_service(self) -> tuple[Any, ActionOutcome | None]:
        from bot.services.ip_ban_service import get_ip_ban_service

        service = get_ip_ban_service()
        if service is None:
            return None, failed("Služba IP banů neběží.")
        return service, None

    async def _is_banned(self, guild: discord.Guild, user_id: int) -> bool:
        try:
            await guild.fetch_ban(discord.Object(id=user_id))
        except discord.NotFound:
            return False
        except (discord.Forbidden, discord.HTTPException):
            # Cannot tell — let the ban attempt itself decide.
            return False
        return True

    def stats(self) -> dict[str, int]:
        return {
            "processed": self.processed,
            "refused": self.refused_count,
            "failed": self.failed_count,
            "stale_closed": self.stale_closed,
        }


def _is_timed_out(member: Any) -> bool:
    """True when the member is currently muted by Discord's timeout."""
    checker = getattr(member, "is_timed_out", None)
    if callable(checker):
        try:
            return bool(checker())
        except Exception:  # pragma: no cover - defensive
            pass
    until = getattr(member, "timed_out_until", None)
    if until is None:
        return False
    try:
        return until > datetime.now(UTC)
    except TypeError:  # pragma: no cover - naive datetime from a stub
        return True


async def setup(bot: commands.Bot):
    await bot.add_cog(BotActionsCog(bot))
