"""
bot/cogs/auth_management_cog.py
Yearly re-verification campaign and verification enforcement.

Rewritten 2026-08-02 after reviewing the August campaign. Three things turned
out to be wrong, and all three are fixed here:

1. **Scope.** The purge removed *all* roles except protected ones, even though
   verification only grants Student/Teacher (`auth_service.assign_discord_role`).
   People also lost roles they had set themselves: faculty, year, gaming roles, 18+.
   Symmetry now applies: **re-verification removes exactly what verification grants**
   (see `sso_managed_role_ids`).

2. **Persistence.** Role backups and queue state lived in JSON files inside a
   container without `/app/data` mounted. One Watchtower update =
   2 939 people without roles and no way to restore them. State now lives in the
   database (`ReverificationQueries`); the JSON is imported once at startup.

3. **Delivery.** When a DM failed, the bot pinged the person in a channel and
   **deleted the message after five seconds**, so 1 123 people effectively got
   nothing. Unreachable users are now recorded and get one persistent, batched
   announcement.
"""

import asyncio
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.queries.reverification_queries import ReverificationQueries, current_campaign
from bot.services.logging_service import LogLevel

logger = logging.getLogger(__name__)

# How many people to process per batch and how often batches run. This protects
# the Discord API (rate limits), NOT people: it still drains the whole queue, just slower.
# Blast radius is handled by the waves below.
BATCH_SIZE = 100
BATCH_INTERVAL_MINUTES = 5
# Delay between individual DMs.
#
# The history of this constant is instructive. The original 0.5 s produced 112x HTTP 429.
# Raising it to 1.2 s removed the rate limits, but that was the smaller
# problem. The bigger one showed up on 2026-08-03: after roughly 1 830 DMs sent,
# **Discord quarantined the bot for spam** (error 20026) and from 3 a.m.
# not a single message went through. A rate limit can be waited out; a spam flag cannot.
#
# So 5 s is not caution about 429s, it is about the bot being allowed to send at all.
# Combined with a wave of 100 people per day, that means ~8 minutes of continuous sending
# per day, far below anything that looks like a mass mailing.
DM_DELAY_S = float(os.getenv("REVERIFY_DM_DELAY_S", "5") or "5")
# How many mentions fit into one public reminder.
MENTIONS_PER_MESSAGE = 40

# --- Waves ----------------------------------------------------------------- #
# The August campaign removed verification from 3 083 people in one night. By the
# time anyone noticed in the morning that it also took roles verification never
# granted, it was done. The campaign therefore runs in spaced waves: between waves
# there is time to notice that something is wrong and stop it.
#
# The first wave is a smaller **pilot**. After it, the campaign pauses itself and waits for
# `/auth campaign action:resume`. This turns an irreversible action into one
# with a checkpoint, which is the whole point.
# Lowered 2026-08-03 after the Discord quarantine (see DM_DELAY_S). A hundred people a day
# means a campaign over 3 000 people takes a month, which is perfectly fine for a yearly
# task and not worth the risk of a second flag. After the quarantine the pilot wave is
# deliberately even smaller: the first thing we want to know after unblocking is
# whether DMs go through at all.
WAVE_SIZE = int(os.getenv("REVERIFY_WAVE_SIZE", "100") or "100")
PILOT_WAVE_SIZE = int(os.getenv("REVERIFY_PILOT_SIZE", "25") or "25")
WAVE_INTERVAL_HOURS = float(os.getenv("REVERIFY_WAVE_INTERVAL_HOURS", "24") or "24")


def wave_size_for(
    wave_index: int, *, pilot_size: int = PILOT_WAVE_SIZE, size: int = WAVE_SIZE
) -> int:
    """How many people belong in the given wave. Pure function.

    Wave zero is the smaller pilot: if something is wrong, fifty people pay
    for it instead of three thousand.
    """
    return max(1, pilot_size if wave_index <= 0 else size)


def next_wave_action(
    now: datetime,
    *,
    paused: bool,
    queue_len: int,
    wave_remaining: int,
    wave_started_at: datetime | None,
    interval_hours: float = WAVE_INTERVAL_HOURS,
) -> str:
    """What the campaign should do now. Pure function, so it can be tested without Discord.

    Returns:
      * ``paused``    — someone stopped it (or the pilot wave finished)
      * ``done``      — the queue is empty
      * ``continue``  — the running wave still has people
      * ``start``     — time for the next wave
      * ``wait``      — the gap between waves has not elapsed yet
    """
    if paused:
        return "paused"
    if queue_len <= 0:
        return "done"
    if wave_remaining > 0:
        return "continue"
    if wave_started_at is None:
        return "start"
    elapsed_h = (now - wave_started_at).total_seconds() / 3600.0
    return "start" if elapsed_h >= interval_hours else "wait"


def _clean_role_id_set(*role_ids) -> set[int]:
    """Build a set of valid role IDs, dropping ``None`` and ``0``.

    ``0`` is the sentinel for an unset optional role (moderator/vip default to
    ``"0"`` in the config). No real role has id 0, so in the set it would be
    dead weight at best and would mask a bug at worst.
    """
    out: set[int] = set()
    for rid in role_ids:
        if rid is None:
            continue
        try:
            rid_int = int(rid)
        except (TypeError, ValueError):
            continue
        if rid_int > 0:
            out.add(rid_int)
    return out


def sso_managed_role_ids(config) -> set[int]:
    """Roles granted by verification, and therefore the only ones re-verification removes.

    ``auth_service.assign_discord_role`` assigns only ``student_role_id``
    or ``teacher_role_id``. Faculties (FEI, EKF…), years (1B, 2B…), study
    form and Erasmus are **self-roles** from ``/selfrole_classes``: verification
    never granted them, so it has no business taking them.

    ``REVERIFY_EXTRA_ROLE_IDS`` is an escape hatch in case the set of roles tied
    to verification ever grows, without having to change code.
    """
    ids = _clean_role_id_set(
        getattr(config, "student_role_id", None),
        getattr(config, "teacher_role_id", None),
    )
    extra = os.getenv("REVERIFY_EXTRA_ROLE_IDS", "")
    if extra.strip():
        ids |= _clean_role_id_set(*[p.strip() for p in extra.split(",") if p.strip()])
    return ids


def user_is_active(row) -> bool:
    """Pure helper: is a ``users`` row an active (verified) account?

    Tolerates ``None`` (user not in the DB) and mapping-like rows. Used by
    ``claim_role`` and friends so the gate can be tested without a database.
    """
    if not row:
        return False
    try:
        return row["activity"] == 1
    except (KeyError, TypeError):
        return False


def estimate_purge_minutes(
    queue_len: int, batch_size: int = BATCH_SIZE, interval_minutes: int = BATCH_INTERVAL_MINUTES
) -> float:
    """Pure helper: estimated remaining purge time in minutes."""
    if queue_len <= 0 or batch_size <= 0:
        return 0.0
    import math

    batches = math.ceil(queue_len / batch_size)
    return round(batches * interval_minutes, 1)


def should_start_campaign(now: datetime, state: dict | None, campaign: str) -> bool:
    """Should the yearly campaign start today?

    A pure function, because this is exactly where a silent bug lived: the original
    code only checked ``not purge_in_progress``. When the bot crashed on August 1st
    and restarted after the purge had finished, ``daily_check`` ran right after startup
    and **started the whole campaign again**, this time against people who had just
    verified that morning.

    The campaign is therefore started only if it has neither run nor finished for
    the given ``campaign`` (YYYY-MM).
    """
    if now.month != 8 or now.day != 1:
        return False
    if not state:
        return True
    if state.get("in_progress"):
        return False
    return state.get("campaign") != campaign


class AuthManagementCog(commands.Cog):
    """Manages the yearly re-verification and verification enforcement."""

    # Staff command group. Defined at class level so discord.py registers it
    # when the cog is added; the central guild-only sync is in main._sync_app_commands.
    auth = app_commands.Group(
        name="auth",
        description="Verification management (staff)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot, db_pool, config, embed_logger):
        self.bot = bot
        self.db_pool = db_pool
        self.config = config
        self.embed_logger = embed_logger

        # Last copy of the data from the JSON-file era. It is imported into the
        # database once and never touched again (not deleted: it is a backup copy).
        self.legacy_backup_file = Path("data/role_backups.json")

        self.purge_in_progress = False
        self.purge_queue: list[int] = []
        self.campaign: str = current_campaign()
        # Wave state; see next_wave_action / wave_size_for.
        self.wave_index: int = 0
        self.wave_remaining: int = 0
        self.wave_started_at: datetime | None = None
        self.paused: bool = False
        self.protected_roles: set[int] = set()
        self._schema_ready = False

        self.load_config()

        self.daily_check.start()
        self.purge_processor.start()

    def cog_unload(self):
        self.daily_check.cancel()
        self.purge_processor.cancel()

    def load_config(self):
        """Load protected roles from the config (without None and the 0 sentinel)."""
        self.protected_roles = _clean_role_id_set(
            self.config.admin_role_id,
            getattr(self.config, "moderator_role_id", None),
            getattr(self.config, "host_role_id", None),
            getattr(self.config, "absolvent_role_id", None),
            getattr(self.config, "vip_role_id", None),
        )

    # ------------------------------------------------------------------ #
    # State (database)
    # ------------------------------------------------------------------ #

    async def ensure_ready(self) -> None:
        """Create the schema, import legacy JSON and load the queue state.

        Called lazily from both loops so the cog constructor does not have to be
        async and a database outage at startup does not take down the whole bot.
        """
        if self._schema_ready or self.db_pool is None:
            return
        try:
            await ReverificationQueries.ensure_schema(self.db_pool)
        except Exception as e:
            logger.error(f"ensure_ready: schéma se nepodařilo založit: {e}")
            return

        # One-time import from a file that survived only by coincidence.
        try:
            if self.legacy_backup_file.exists():
                already = await ReverificationQueries.pending_count(self.db_pool)
                if already == 0:
                    n = await ReverificationQueries.import_legacy_json(
                        self.db_pool, self.legacy_backup_file, campaign="2026-08"
                    )
                    if n:
                        logger.warning(
                            f"Naimportováno {n} záloh rolí ze souboru "
                            f"{self.legacy_backup_file} do databáze"
                        )
                        await self._log_admin(
                            "Zálohy rolí přeneseny do databáze",
                            f"Ze souboru `{self.legacy_backup_file}` naimportováno "
                            f"**{n}** záloh. Stav kampaně už nezávisí na "
                            "efemérním filesystemu kontejneru.",
                            LogLevel.SUCCESS,
                        )
        except Exception as e:
            logger.error(f"ensure_ready: import legacy záloh selhal: {e}")

        try:
            state = await ReverificationQueries.load_state(self.db_pool)
            if state:
                self.purge_in_progress = bool(state.get("in_progress"))
                self.purge_queue = [int(u) for u in (state.get("queue") or [])]
                self.campaign = state.get("campaign") or self.campaign
                self.wave_index = int(state.get("wave_index") or 0)
                self.wave_remaining = int(state.get("wave_remaining") or 0)
                self.wave_started_at = state.get("wave_started_at")
                self.paused = bool(state.get("paused"))
        except Exception as e:
            logger.error(f"ensure_ready: stav kampaně se nepodařilo načíst: {e}")
            return

        self._schema_ready = True

    async def _persist_state(
        self,
        *,
        started: bool = False,
        finished: bool = False,
        wave_started: bool = False,
        persist_wave: bool = False,
    ) -> None:
        try:
            await ReverificationQueries.save_state(
                self.db_pool,
                campaign=self.campaign,
                in_progress=self.purge_in_progress,
                queue=self.purge_queue,
                started=started,
                finished=finished,
                wave_started=wave_started,
                # Wave columns are written only when relevant: a normal batch
                # run has no business overwriting the pause flag or wave number.
                wave_index=self.wave_index if persist_wave else None,
                wave_remaining=self.wave_remaining if persist_wave else None,
                paused=self.paused if persist_wave else None,
            )
        except Exception as e:
            logger.error(f"Stav kampaně se nepodařilo uložit: {e}")

    async def _log_admin(
        self,
        title: str,
        description: str,
        level: LogLevel = LogLevel.INFO,
        fields: dict[str, str] | None = None,
    ) -> None:
        """Send the campaign status to the admin log. Never raises."""
        if not self.embed_logger:
            return
        try:
            await self.embed_logger.log_custom(
                service="Authentication",
                title=title,
                description=description,
                level=level,
                fields=fields or {},
            )
        except Exception as e:
            logger.warning(f"Admin log se nepodařilo odeslat ({title}): {e}")

    # ------------------------------------------------------------------ #
    # Role
    # ------------------------------------------------------------------ #

    async def restore_user_roles(
        self, member: discord.Member, *, via: str = "sso", exclude_sso: bool = False
    ) -> list[str]:
        """Restore backed-up roles. Returns the names of roles actually added.

        ``exclude_sso=True`` skips roles granted by verification. This is the path
        for Host/Absolvent, where the person gets back their own roles (gaming, 18+,
        faculty) but **not** the student identity they have not confirmed.

        The backup is marked as resolved in both cases, so a second call is a
        no-op.
        """
        pending = await ReverificationQueries.get_pending(self.db_pool, member.id)
        if pending is None:
            return []

        guild = member.guild
        managed = sso_managed_role_ids(self.config)
        restored: list[str] = []
        to_add: list[discord.Role] = []

        unresolved: list[int] = []
        for role_id in pending:
            if exclude_sso and role_id in managed:
                continue
            role = guild.get_role(role_id)
            if role is None:
                # The role could not be found: either it was deleted or the cache is
                # cold. The latter is temporary and must not close the backup.
                unresolved.append(role_id)
                continue
            if role not in member.roles:
                to_add.append(role)

        # One API call instead of N: fewer 429s and atomic from Discord's point of view.
        if to_add:
            try:
                await member.add_roles(*to_add, reason="Obnova rolí po re-verifikaci")
                restored = [r.name for r in to_add]
            except discord.Forbidden:
                logger.error(f"Chybí oprávnění vrátit role uživateli {member.id}")
                await self._log_admin(
                    "Role se nepodařilo vrátit",
                    f"<@{member.id}> — bot nemá oprávnění (hierarchie rolí).",
                    LogLevel.ERROR,
                    {"Uživatel": f"<@{member.id}>", "Role": ", ".join(r.name for r in to_add)},
                )
                return []
            except Exception as e:
                logger.error(f"Vrácení rolí uživateli {member.id} selhalo: {e}")
                await self._log_admin(
                    "Role se nepodařilo vrátit",
                    f"<@{member.id}> — {e}",
                    LogLevel.ERROR,
                    {"Uživatel": f"<@{member.id}>"},
                )
                return []

        if restored:
            logger.info(f"Vráceny role uživateli {member.id}: {', '.join(restored)}")

        # Close the backup only when it is really resolved. `mark_restored` used to
        # be called unconditionally, so when a role could not be found
        # (deleted role, cold cache after a restart) the backup was closed for good
        # and the person had no way to get the roles back: `get_pending` returns None
        # and `/auth restore_roles` answers „žádná záloha neexistuje". For the 2 938
        # people still waiting for a restore, that would be a silent, irreversible loss.
        # This runs automatically on every SSO verification, wrapped in an `except`
        # that only warns, so nobody would have noticed.
        if unresolved:
            logger.warning(
                "Záloha pro %s zůstává otevřená — nedohledané role: %s",
                member.id,
                unresolved,
            )
            await self._log_admin(
                "Role se nepodařilo dohledat",
                f"<@{member.id}> — {len(unresolved)} rolí ze zálohy neexistuje "
                "nebo je Discord nevrátil. Záloha zůstává otevřená, "
                "zkusí se znovu příště.",
                LogLevel.WARNING,
                {"Uživatel": f"<@{member.id}>", "ID rolí": str(unresolved)[:900]},
            )
            return restored

        await ReverificationQueries.mark_restored(self.db_pool, member.id, via)
        return restored

    async def remove_verification(self, member: discord.Member, backup_roles: bool = True) -> bool:
        """Remove verification, i.e. the roles verification granted, and nothing more.

        Returns ``True`` only when the removal actually succeeded. Failures
        (missing permissions, database unavailable while saving the backup) used to
        be handled with a silent ``return`` and the caller treated it as success: a
        person who KEPT their roles got the „ověření vypršelo" DM and was counted
        as processed in the admin log. The very observability this was written for
        was lying.
        """
        managed = sso_managed_role_ids(self.config)
        roles_to_remove = [
            r
            for r in member.roles
            if r.id in managed
            and r.id not in self.protected_roles
            and r != member.guild.default_role
        ]

        # If the person has no role from verification, there is nothing to remove and,
        # more importantly, nothing to back up. Writing `activity = 0` without a backup
        # is exactly the situation guarded against below: if STUDENT_ROLE_ID or
        # TEACHER_ROLE_ID were wrong, `roles_to_remove` would be empty for everyone and
        # the campaign would unverify the whole database without touching a single
        # role, leaving nothing to restore from.
        if not roles_to_remove:
            logger.info(
                "remove_verification: %s nemá žádnou roli z ověření, přeskočeno",
                member.id,
            )
            return False

        if backup_roles and roles_to_remove:
            try:
                await ReverificationQueries.save_backup(
                    self.db_pool,
                    member.id,
                    [r.id for r in roles_to_remove],
                    campaign=self.campaign,
                )
            except Exception as e:
                # No backup, no removal: otherwise there is nothing to restore.
                logger.error(f"Záloha rolí pro {member.id} selhala, ověření ponecháno: {e}")
                return False

        if roles_to_remove:
            try:
                await member.remove_roles(*roles_to_remove, reason="Vyžádána roční re-verifikace")
            except discord.Forbidden:
                logger.error(f"Chybí oprávnění odebrat role uživateli {member.id}")
                await self._log_admin(
                    "Role se nepodařilo odebrat",
                    f"<@{member.id}> — bot nemá oprávnění (hierarchie rolí).",
                    LogLevel.WARNING,
                    {"Uživatel": f"<@{member.id}>"},
                )
                return False
            except Exception as e:
                logger.error(f"Odebrání rolí uživateli {member.id} selhalo: {e}")
                return False

        if self.db_pool is None:
            logger.warning(
                f"remove_verification: db_pool je None, DB update pro {member.id} přeskočen"
            )
            return False
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute("UPDATE users SET activity = 0 WHERE id = $1", member.id)
        except Exception as e:
            logger.error(f"remove_verification: DB update pro {member.id} selhal: {e}")
            return False
        return True

    def is_protected(self, member: discord.Member) -> bool:
        """Is the member protected from having verification removed?

        The fallback to the Discord `administrator` permission matters here:
        `MODERATOR_ROLE_ID` and `VIP_ROLE_ID` default to ``"0"`` in the config and
        `_clean_role_id_set` drops zero. On a server where those roles are not
        set (which is the state of the production `.env`), `protected_roles`
        contains only admin/host/absolvent, and **every moderator, VIP and admin
        without a configured role would end up queued for verification removal**.
        `is_admin` has that fallback; it was forgotten here.
        """
        if any(role.id in self.protected_roles for role in member.roles):
            return True
        perms = getattr(member, "guild_permissions", None)
        return bool(perms and (perms.administrator or perms.manage_guild or perms.ban_members))

    def _admin_role_ids(self) -> set[int]:
        """Roles that grant management access (admin + moderator), without 0."""
        return _clean_role_id_set(
            self.config.admin_role_id,
            getattr(self.config, "moderator_role_id", None),
        )

    def is_admin(self, member: discord.Member) -> bool:
        """Does the member hold an admin/mod role, or have admin permission outright?

        The fallback to the Discord ``administrator`` permission means a freshly
        set up server (unset moderator role, wrong IDs) does not lock real admins
        out.
        """
        admin_ids = self._admin_role_ids()
        if any(r.id in admin_ids for r in getattr(member, "roles", [])):
            return True
        perms = getattr(member, "guild_permissions", None)
        return bool(perms and perms.administrator)

    # ------------------------------------------------------------------ #
    # Delivering prompts
    # ------------------------------------------------------------------ #

    def _reverify_embed(self, *, forced_by_staff: bool = False) -> discord.Embed:
        """Verification prompt, in Czech and English."""
        if forced_by_staff:
            title = "🔐 Vyžadováno nové ověření / Re-verification required"
            intro = (
                "Administrátor tě požádal o nové ověření VŠB účtu.\n"
                "*An administrator has asked you to verify your VSB account again.*"
            )
        else:
            title = "🔐 Roční ověření VŠB účtu / Yearly VSB verification"
            intro = (
                "Platnost tvého ověření vypršela — jednou ročně si ověření "
                "obnovujeme, aby na serveru zůstali skuteční studenti a zaměstnanci.\n"
                "*Your verification has expired. We refresh it once a year so the "
                "server stays students and staff only.*"
            )

        embed = discord.Embed(
            title=title,
            description=intro,
            color=discord.Color.blurple(),
            timestamp=datetime.now(UTC),
        )
        embed.add_field(
            name="Co teď? / What now?",
            value=(
                f"Přihlas se přes VŠB SSO v kanálu "
                f"<#{self.config.verification_channel_id}>. Trvá to minutu.\n"
                f"*Verify via VSB SSO in <#{self.config.verification_channel_id}>. "
                "It takes a minute.*"
            ),
            inline=False,
        )
        embed.add_field(
            name="Co jsi ztratil / What you lost",
            value=(
                "Jen roli **Student**/**Teacher**. Fakulta, ročník, herní role "
                "i ostatní role ti zůstaly.\n"
                "*Only the **Student**/**Teacher** role. Your faculty, year, game "
                "and other roles are untouched.*"
            ),
            inline=False,
        )
        embed.add_field(
            name="Už nestuduješ? / No longer a student?",
            value=(
                "Ve verifikačním kanálu si vezmi roli **Absolvent** nebo **Host** "
                "a zůstaň s námi.\n"
                "*Grab the **Absolvent** or **Host** role in the verification "
                "channel and stay with us.*"
            ),
            inline=False,
        )
        embed.set_footer(text="VŠB Discord")
        return embed

    def _reverify_view(self) -> discord.ui.View | None:
        """Button leading straight to the verification channel.

        Without it, people have to find the channel themselves. For a message sent
        to thousands, one extra click makes a measurable difference in how many return.
        """
        try:
            guild_id = int(self.config.guild_id)
            channel_id = int(self.config.verification_channel_id)
            if not guild_id or not channel_id:
                return None
            view = discord.ui.View()
            view.add_item(
                discord.ui.Button(
                    label="Přejít k ověření / Go verify",
                    style=discord.ButtonStyle.link,
                    url=f"https://discord.com/channels/{guild_id}/{channel_id}",
                    emoji="🔐",
                )
            )
            return view
        except Exception as e:
            logger.debug("Tlačítko k ověření se nepodařilo sestavit: %s", e)
            return None

    async def notify_user(
        self, user_id: int, embed: discord.Embed, *, campaign: str | None = None
    ) -> str:
        """Send the prompt via DM. Returns ``dm`` or ``unreachable``.

        Unlike the original version, there is **no** fallback that pings in a channel
        and deletes the message after five seconds. Such a ping was seen only by
        whoever happened to be looking, so 1 123 people effectively got nothing.
        Unreachable users are recorded instead and get one persistent batched
        announcement (``announce_unreachable``).
        """
        campaign = campaign or self.campaign
        method = "unreachable"
        err: str | None = None

        try:
            user = self.bot.get_user(int(user_id)) or await self.bot.fetch_user(int(user_id))
            view = self._reverify_view()
            await user.send(embed=embed, view=view) if view else await user.send(embed=embed)
            method = "dm"
            logger.info(f"Výzva k re-verifikaci odeslána do DM uživateli {user_id}")
        except discord.Forbidden:
            err = "zavřené DM"
        except discord.HTTPException as e:
            err = f"HTTP {getattr(e, 'status', '?')}: {e}"
            # On 429, wait so we do not make things worse for the rest of the batch.
            if getattr(e, "status", None) == 429:
                retry = float(getattr(e, "retry_after", 5.0) or 5.0)
                logger.warning(f"Rate limit při DM {user_id}, čekám {retry:.1f}s")
                await asyncio.sleep(min(retry, 60.0))
        except Exception as e:  # we want to know the reason, not swallow it
            err = str(e)

        if err:
            logger.info(f"DM uživateli {user_id} neprošlo ({err})")

        try:
            await ReverificationQueries.record_notice(
                self.db_pool, int(user_id), campaign=campaign, method=method, error=err
            )
        except Exception as e:
            logger.warning(f"Záznam o doručení pro {user_id} se nepodařilo uložit: {e}")

        return method

    async def announce_unreachable(self) -> int:
        """One persistent announcement for those whose DM did not go through.

        Mentions are sent in batches to the verification channel and **are not
        deleted**. It is the only way to reach someone with closed DMs without
        flooding the channel with a thousand separate messages.
        """
        if self.db_pool is None:
            return 0
        try:
            ids = await ReverificationQueries.unreachable(self.db_pool, self.campaign)
        except Exception as e:
            logger.error(f"Seznam nedoručených se nepodařilo načíst: {e}")
            return 0
        if not ids:
            return 0

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return 0
        channel = guild.get_channel(int(self.config.verification_channel_id))
        if channel is None:
            logger.error("announce_unreachable: verifikační kanál nenalezen")
            return 0

        # Only those still on the server.
        present = [uid for uid in ids if guild.get_member(uid) is not None]
        if not present:
            return 0

        try:
            await channel.send(embed=self._reverify_embed())
        except Exception as e:
            logger.error(f"announce_unreachable: úvodní embed se neodeslal: {e}")
            return 0

        sent = 0
        for i in range(0, len(present), MENTIONS_PER_MESSAGE):
            chunk = present[i : i + MENTIONS_PER_MESSAGE]
            try:
                await channel.send(
                    "Nešlo nám vás zastihnout v soukromé zprávě: "
                    + " ".join(f"<@{u}>" for u in chunk),
                    allowed_mentions=discord.AllowedMentions(users=True),
                )
                sent += len(chunk)
                await asyncio.sleep(2.0)
            except Exception as e:
                logger.error(f"announce_unreachable: dávka se neodeslala: {e}")
                break

        await self._log_admin(
            "Veřejná připomínka odeslána",
            f"Zmíněno **{sent}** lidí, kterým neprošla soukromá zpráva.",
            LogLevel.INFO,
            {"Kampaň": self.campaign, "Kanál": f"<#{self.config.verification_channel_id}>"},
        )
        return sent

    # ------------------------------------------------------------------ #
    # Loops
    # ------------------------------------------------------------------ #

    @tasks.loop(hours=24)
    async def daily_check(self):
        """Daily check: the August campaign and the advance warning."""
        if self.db_pool is None:
            return
        await self.ensure_ready()

        now = datetime.now(UTC)
        campaign = current_campaign(now)

        try:
            state = await ReverificationQueries.load_state(self.db_pool)
        except Exception as e:
            logger.error(f"daily_check: stav se nepodařilo načíst: {e}")
            return

        if should_start_campaign(now, state, campaign):
            self.campaign = campaign
            await self.start_yearly_purge()

        if now.month == 7 and now.day == 1:
            await self.send_reverification_warnings()

    async def _begin_wave(self) -> None:
        """Open the next wave and announce it."""
        size = wave_size_for(self.wave_index)
        self.wave_remaining = min(size, len(self.purge_queue))
        self.wave_started_at = datetime.now(UTC)
        await self._persist_state(wave_started=True, persist_wave=True)

        pilot = self.wave_index == 0
        await self._log_admin(
            f"Re-verifikace: {'pilotní vlna' if pilot else f'vlna {self.wave_index + 1}'} začíná",
            (
                f"Oslovujeme **{self.wave_remaining}** lidí"
                + (
                    ". Po pilotní vlně se kampaň **sama zastaví** a počká na "
                    "`/auth campaign action:resume`."
                    if pilot
                    else f", ve frontě jich zbývá {len(self.purge_queue)}."
                )
            ),
            LogLevel.WARNING,
            {
                "Kampaň": self.campaign,
                "Vlna": str(self.wave_index + 1),
                "Velikost vlny": str(self.wave_remaining),
                "Zbývá ve frontě": str(len(self.purge_queue)),
                "Další vlna": f"za {WAVE_INTERVAL_HOURS:g} h",
            },
        )

    async def _finish_wave(self) -> None:
        """Close the wave. After the pilot wave, pause the campaign.

        This is the whole point of waves: between them there is time to notice that
        something is wrong. In August 2026 the bug was discovered in the morning,
        after 3 083 people had already been processed; with a pilot wave it would
        have been fifty.
        """
        pilot = self.wave_index == 0
        stats = await ReverificationQueries.notice_stats(self.db_pool, self.campaign)
        restores = await ReverificationQueries.restore_stats(self.db_pool, self.campaign)

        self.wave_index += 1
        if pilot:
            self.paused = True
        await self._persist_state(persist_wave=True)

        await self._log_admin(
            (
                "Re-verifikace: pilotní vlna dokončena — ČEKÁM NA POKYN"
                if pilot
                else f"Re-verifikace: vlna {self.wave_index} dokončena"
            ),
            (
                "Zkontroluj, že lidem zůstaly ostatní role a že jim výzva došla. "
                "Pokračuje se příkazem `/auth campaign action:resume`, "
                "ukončí `/auth campaign action:stop`."
                if pilot
                else f"Další vlna za {WAVE_INTERVAL_HOURS:g} h. "
                f"Ve frontě zbývá {len(self.purge_queue)} lidí."
            ),
            LogLevel.CRITICAL if pilot else LogLevel.INFO,
            {
                "Kampaň": self.campaign,
                "Zbývá ve frontě": str(len(self.purge_queue)),
                "DM doručeno": str(stats.get("dm", 0)),
                "Nedoručitelných": str(stats.get("unreachable", 0)),
                "Už se vrátilo": str(restores.get("sso", 0)),
            },
        )

    @tasks.loop(minutes=BATCH_INTERVAL_MINUTES)
    async def purge_processor(self):
        """Process the queue in batches, within the currently running wave."""
        if self.db_pool is None:
            return
        await self.ensure_ready()

        if not self.purge_in_progress or not self.purge_queue:
            return

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return

        action = next_wave_action(
            datetime.now(UTC),
            paused=self.paused,
            queue_len=len(self.purge_queue),
            wave_remaining=self.wave_remaining,
            wave_started_at=self.wave_started_at,
        )
        if action in ("paused", "wait", "done"):
            return
        if action == "start":
            await self._begin_wave()

        # Within a wave, work in batches because of rate limits.
        take = min(BATCH_SIZE, self.wave_remaining, len(self.purge_queue))
        if take <= 0:
            return
        batch = self.purge_queue[:take]
        self.purge_queue = self.purge_queue[take:]
        self.wave_remaining -= len(batch)
        remaining = len(self.purge_queue)

        embed = self._reverify_embed()
        stats = {"removed": 0, "dm": 0, "unreachable": 0, "skipped": 0, "failed": 0}

        for idx, user_id in enumerate(batch):
            # Brake inside the batch. Without this check, neither `/auth campaign
            # action:pause` nor `action:stop` stops a batch in progress:
            # `batch` is a local list and the loop contains `await`, so the
            # slash command runs between two users, announces „nikomu dalšímu
            # se nic neodebere", and the remaining up to 100 people lose verification
            # anyway. Exactly what the checkpoint was supposed to prevent.
            if self.paused or not self.purge_in_progress:
                # Put the unprocessed users back at the head of the queue so we keep them.
                if self.purge_in_progress:
                    self.purge_queue = list(batch[idx:]) + self.purge_queue
                    self.wave_remaining += len(batch) - idx
                logger.info(
                    "[Reverifikace] dávka zastavena na %d/%d (pauza=%s)",
                    idx,
                    len(batch),
                    self.paused,
                )
                stats["skipped"] += len(batch) - idx
                break

            try:
                member = guild.get_member(int(user_id))
                if not member or self.is_protected(member):
                    stats["skipped"] += 1
                    continue
                if not await self.remove_verification(member):
                    # Removal failed (missing permissions, backup could not be saved).
                    # The user KEPT their roles, so we must not send the
                    # „ověření vypršelo" prompt or count them as processed,
                    # otherwise they get a confusing DM and the stats lie.
                    stats["failed"] += 1
                    continue
                stats["removed"] += 1
                method = await self.notify_user(int(user_id), embed)
                stats[method if method in stats else "unreachable"] += 1
                await asyncio.sleep(DM_DELAY_S)
            except Exception as e:
                stats["failed"] += 1
                logger.error(f"Chyba při zpracování {user_id}: {e}")

        # Safeguard against a wrong role configuration. When a whole batch removed
        # verification from nobody at all, that is not normal operation: the most likely
        # cause is a wrong STUDENT_ROLE_ID / TEACHER_ROLE_ID, where
        # `roles_to_remove` comes out empty for everyone. Without this brake the
        # campaign would silently run through the whole queue "with nothing to do" and
        # nobody would notice that nothing happened, or worse, that something else did.
        if stats["removed"] == 0 and (stats["failed"] + stats["skipped"]) == len(batch) and batch:
            self.paused = True
            await self._persist_state(persist_wave=True)
            await self._log_admin(
                "Re-verifikace POZASTAVENA — dávka neodebrala nikomu nic",
                f"Celá dávka ({len(batch)} lidí) skončila bez jediného odebrání. "
                "To bývá špatně nastavené `STUDENT_ROLE_ID` / `TEACHER_ROLE_ID`, "
                "chybějící oprávnění bota, nebo nedostupná databáze. "
                "Kampaň jsem zastavil, než se prožene zbytkem fronty naprázdno.",
                LogLevel.CRITICAL,
                {
                    "Kampaň": self.campaign,
                    "Přeskočeno": str(stats["skipped"]),
                    "Chyb": str(stats["failed"]),
                    "Zbývá ve frontě": str(len(self.purge_queue)),
                    "Pokračovat": "`/auth campaign action:resume`",
                },
            )

        await self._persist_state(persist_wave=True)

        # Progress to the admin log: previously nothing was logged between start and end.
        await self._log_admin(
            "Re-verifikace: dávka zpracována",
            f"Vlna {self.wave_index + 1}: ve vlně zbývá **{self.wave_remaining}**, "
            f"v celé frontě **{remaining}** lidí.",
            LogLevel.INFO,
            {
                "Kampaň": self.campaign,
                "Odebráno": str(stats["removed"]),
                "DM doručeno": str(stats["dm"]),
                "Nedoručitelných": str(stats["unreachable"]),
                "Přeskočeno": str(stats["skipped"]),
                "Chyb": str(stats["failed"]),
                "Zbývá celkem": str(remaining),
            },
        )

        # End of wave (queue not empty yet): summary and pause if applicable.
        if self.wave_remaining <= 0 and self.purge_queue and not self.paused:
            await self._finish_wave()

        # `purge_in_progress` in the condition matters: `/auth campaign
        # action:stop` empties the queue, and without this check the finishing
        # batch would treat it as a proper campaign completion: it would post
        # „Re-verifikace dokončena" to the admin log right next to „Re-verifikace ukončena"
        # and, worse, run `announce_unreachable()`, i.e. public mentions of people
        # in the channel. Exactly when the admin wanted to stop the campaign quietly.
        if not self.purge_queue and self.purge_in_progress:
            self.purge_in_progress = False
            await self._persist_state(finished=True)
            logger.info("Roční re-verifikační kampaň dokončena")

            notices = await ReverificationQueries.notice_stats(self.db_pool, self.campaign)
            pending = await ReverificationQueries.pending_count(self.db_pool, self.campaign)
            await self._log_admin(
                "Re-verifikace dokončena",
                "Fronta je prázdná. Následuje veřejná připomínka pro ty, " "komu neprošlo DM.",
                LogLevel.SUCCESS,
                {
                    "Kampaň": self.campaign,
                    "DM doručeno": str(notices.get("dm", 0)),
                    "Nedoručitelných": str(notices.get("unreachable", 0)),
                    "Čeká na návrat": str(pending),
                },
            )
            await self.announce_unreachable()

    @daily_check.before_loop
    async def _before_daily_check(self):
        await self.bot.wait_until_ready()

    @purge_processor.before_loop
    async def _before_purge_processor(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ #
    # Campaign
    # ------------------------------------------------------------------ #

    async def start_yearly_purge(self):
        """Build the queue and start the campaign."""
        logger.info("Spouštím roční re-verifikační kampaň")
        await self.ensure_ready()

        if self.db_pool is None:
            logger.warning("start_yearly_purge: db_pool je None, frontu nelze sestavit")
            return

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return

        try:
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch("SELECT id FROM users WHERE activity = 1")
        except Exception as e:
            logger.error(f"start_yearly_purge: načtení ověřených selhalo: {e}")
            return

        self.purge_queue = []
        for row in rows:
            member = guild.get_member(int(row["id"]))
            if member and not self.is_protected(member):
                self.purge_queue.append(int(row["id"]))

        self.purge_in_progress = True
        # A new campaign always starts with a pilot wave and no inherited pause.
        self.wave_index = 0
        self.wave_remaining = 0
        self.wave_started_at = None
        self.paused = False
        await self._persist_state(started=True, persist_wave=True)
        try:
            await ReverificationQueries.save_state(
                self.db_pool,
                campaign=self.campaign,
                in_progress=True,
                queue=self.purge_queue,
                total=len(self.purge_queue),
                processed=0,
            )
        except Exception as e:
            logger.warning(f"Celkový počet se nepodařilo uložit: {e}")

        logger.info(f"Fronta sestavena: {len(self.purge_queue)} lidí")

        managed = sso_managed_role_ids(self.config)
        role_names = []
        for rid in managed:
            role = guild.get_role(rid)
            role_names.append(role.name if role else str(rid))

        await self._log_admin(
            "Re-verifikace zahájena",
            f"Začíná odebírání ověření **{len(self.purge_queue)}** lidem.",
            LogLevel.WARNING,
            {
                "Kampaň": self.campaign,
                "Celkem": str(len(self.purge_queue)),
                "Odebírané role": ", ".join(role_names) or "—",
                "Dávka": f"{BATCH_SIZE} / {BATCH_INTERVAL_MINUTES} min",
                "Odhad": f"{estimate_purge_minutes(len(self.purge_queue))} min",
            },
        )

    async def send_reverification_warnings(self):
        """Warning 30 days in advance."""
        await self.ensure_ready()
        if self.db_pool is None:
            logger.warning("send_reverification_warnings: db_pool je None, přeskočeno")
            return

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return

        try:
            # ~11 months. The cutoff is computed in SQL because `verified_at` is a
            # naive UTC `TIMESTAMP`: binding an aware Python datetime to it fails.
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id FROM users WHERE activity = 1 "
                    "AND (verified_at IS NULL OR verified_at < now() - INTERVAL '335 days')"
                )
        except Exception as e:
            logger.error(f"send_reverification_warnings: dotaz selhal: {e}")
            return

        embed = discord.Embed(
            title="⚠️ Ověření brzy vyprší / Verification expiring soon",
            description=(
                "Tvoje ověření VŠB účtu vyprší za **30 dní**.\n"
                "Ověř se prosím do 1. srpna a nic neztratíš.\n\n"
                "*Your VSB verification expires in **30 days**. Please re-verify "
                "before August 1st.*"
            ),
            color=discord.Color.yellow(),
            timestamp=datetime.now(UTC),
        )
        embed.add_field(
            name="Kde? / Where?",
            value=f"<#{self.config.verification_channel_id}>",
            inline=False,
        )

        notified = 0
        for row in rows:
            member = guild.get_member(int(row["id"]))
            if member and not self.is_protected(member):
                if await self.notify_user(int(row["id"]), embed) == "dm":
                    notified += 1
                await asyncio.sleep(DM_DELAY_S)

        logger.info(f"Odesláno {notified} upozornění na blížící se re-verifikaci")
        await self._log_admin(
            "Upozornění 30 dní předem odesláno",
            f"Doručeno **{notified}** lidem.",
            LogLevel.INFO,
            {"Kampaň": self.campaign},
        )

    # ------------------------------------------------------------------ #
    # Slash commands
    # ------------------------------------------------------------------ #

    @auth.command(name="force_reverify", description="Require a user to verify again")
    @app_commands.describe(
        user="A specific user",
        all_users="Require it from EVERYONE (dangerous!)",
    )
    async def force_reverify(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
        all_users: bool = False,
    ):
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná. / Database is unavailable.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()

        if all_users:
            await interaction.followup.send(
                "⚠️ Spouštím re-verifikaci pro všechny…", ephemeral=True
            )
            self.campaign = current_campaign()
            await self.start_yearly_purge()
            await self._log_admin(
                "Re-verifikace spuštěna ručně",
                f"<@{interaction.user.id}> spustil kampaň pro všechny.",
                LogLevel.WARNING,
                {"Spustil": f"<@{interaction.user.id}>", "Kampaň": self.campaign},
            )

        elif user:
            if self.is_protected(user):
                await interaction.followup.send(
                    f"⚠️ {user.mention} má chráněnou roli — ověření se neodebírá.",
                    ephemeral=True,
                )
                return

            if not await self.remove_verification(user):
                # Distinguish two completely different reasons for False. Both cases
                # used to claim „role mu zůstaly, zkontroluj hierarchii", which for
                # someone with no SSO role at all sent the admin off to fix a
                # problem that did not exist.
                managed = sso_managed_role_ids(self.config)
                nema_co_odebrat = not any(r.id in managed for r in user.roles)
                await interaction.followup.send(
                    (
                        f"ℹ️ {user.mention} žádnou roli z ověření nemá, není co odebírat. "
                        "V databázi mu ale ověření zůstalo — pokud ho chceš zneplatnit, "
                        "řekni a doplním na to příkaz."
                        if nema_co_odebrat
                        else f"❌ Ověření se uživateli {user.mention} nepodařilo odebrat — "
                        "role mu zůstaly. Zkontroluj hierarchii rolí a dostupnost databáze; "
                        "podrobnosti jsou v admin logu."
                    ),
                    ephemeral=True,
                )
                return

            method = await self.notify_user(user.id, self._reverify_embed(forced_by_staff=True))
            hint = (
                "Výzva doručena do DM."
                if method == "dm"
                else "⚠️ DM neprošlo (zavřené soukromé zprávy) — dej mu vědět jinak."
            )
            await interaction.followup.send(
                f"Ověření odebráno uživateli {user.mention}. {hint}", ephemeral=True
            )
            await self._log_admin(
                "Vyžádáno nové ověření",
                f"<@{interaction.user.id}> odebral ověření uživateli <@{user.id}>.",
                LogLevel.WARNING,
                {
                    "Uživatel": f"<@{user.id}>",
                    "Provedl": f"<@{interaction.user.id}>",
                    "Doručení": method,
                },
            )

        else:
            await interaction.followup.send(
                "Zadej uživatele, nebo použij all_users=True", ephemeral=True
            )

    @auth.command(name="user_cas_info", description="Show a user's CAS attributes")
    @app_commands.describe(user="User to inspect")
    async def user_cas_info(self, interaction: discord.Interaction, user: discord.Member):
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná. / Database is unavailable.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            async with self.db_pool.acquire() as conn:
                record = await conn.fetchrow("SELECT * FROM users WHERE id = $1", user.id)
        except Exception as e:
            logger.error(f"user_cas_info: dotaz pro {user.id} selhal: {e}")
            await interaction.followup.send(
                "❌ Nepodařilo se načíst data z databáze. / Failed to load data.",
                ephemeral=True,
            )
            return

        if not record:
            await interaction.followup.send(
                "Uživatel není v databázi (neověřený). / User not found in database.",
                ephemeral=True,
            )
            return

        import json as _json

        row = dict(record)

        embed = discord.Embed(
            title=f"CAS Info: {user.name}", color=discord.Color.blue(), timestamp=datetime.now(UTC)
        )
        embed.add_field(name="Discord ID", value=str(row.get("id")), inline=True)
        embed.add_field(name="VŠB login", value=row.get("login") or "N/A", inline=True)
        embed.add_field(
            name="Stav",
            value="✅ Ověřený" if row.get("activity") == 1 else "❌ Neověřený",
            inline=True,
        )
        embed.add_field(
            name="Typ", value="Zaměstnanec" if row.get("type") == 2 else "Student", inline=True
        )
        embed.add_field(name="Jméno", value=row.get("real_name") or "N/A", inline=False)

        verified_at = row.get("verified_at")
        if verified_at and hasattr(verified_at, "strftime"):
            embed.add_field(
                name="Ověřeno", value=verified_at.strftime("%Y-%m-%d %H:%M UTC"), inline=True
            )

        # Waiting for roles to be restored?
        try:
            pending = await ReverificationQueries.get_pending(self.db_pool, user.id)
            if pending:
                names = []
                for rid in pending:
                    r = interaction.guild.get_role(rid) if interaction.guild else None
                    names.append(r.name if r else str(rid))
                embed.add_field(
                    name="Čeká na vrácení",
                    value=", ".join(names)[:1024],
                    inline=False,
                )
        except Exception as e:
            logger.warning(f"user_cas_info: zálohu se nepodařilo načíst: {e}")

        attrs = row.get("attributes")
        if attrs:
            if isinstance(attrs, str):
                try:
                    attrs = _json.loads(attrs)
                except (_json.JSONDecodeError, TypeError):
                    attrs = None
            if isinstance(attrs, dict):
                for field_name in ("mail", "eduPersonAffiliation", "groups", "cn"):
                    if field_name in attrs:
                        value = attrs[field_name]
                        if isinstance(value, list):
                            value = ", ".join(str(v) for v in value)
                        if value:
                            embed.add_field(name=field_name, value=str(value)[:1024], inline=False)

        await interaction.followup.send(embed=embed, ephemeral=True)

    @auth.command(name="restore_roles", description="Manually restore backed-up roles")
    @app_commands.describe(user="User whose roles to restore")
    async def restore_roles(self, interaction: discord.Interaction, user: discord.Member):
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná. / Database is unavailable.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()

        pending = await ReverificationQueries.get_pending(self.db_pool, user.id)
        if pending is None:
            await interaction.followup.send(
                f"Pro {user.mention} není žádná záloha rolí.", ephemeral=True
            )
            return

        restored = await self.restore_user_roles(user, via="staff")

        # If staff also restored a role granted by verification, the database must be
        # brought in line too. Otherwise a permanent mismatch appears: the person has the
        # Student role but `activity = 0`, so `/verify status` shows ❌ and, worse,
        # **the next campaign never queues them** (`WHERE activity = 1`), so they
        # keep the role forever, outside any control.
        managed = sso_managed_role_ids(self.config)
        # `user.roles` is a cache that only updates when the gateway event for the
        # role change arrives, which is usually AFTER `add_roles` returns; so the
        # roles that were just restored are also matched by name.
        managed_names = {
            role.name for rid in managed if (role := user.guild.get_role(rid)) is not None
        }
        vratil_sso_roli = any(name in managed_names for name in restored) or any(
            r.id in managed for r in user.roles
        )
        if vratil_sso_roli and self.db_pool is not None:
            try:
                async with self.db_pool.acquire() as conn:
                    await conn.execute("UPDATE users SET activity = 1 WHERE id = $1", user.id)
            except Exception as e:
                logger.error(f"restore_roles: activity se nepodařilo srovnat pro {user.id}: {e}")

        if restored:
            await interaction.followup.send(
                f"Vráceno {len(restored)} rolí uživateli {user.mention}: " f"{', '.join(restored)}",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"Záloha pro {user.mention} uzavřena, ale žádnou roli nešlo vrátit "
                "(už je má, nebo role neexistují).",
                ephemeral=True,
            )
        await self._log_admin(
            "Role vráceny ručně",
            f"<@{interaction.user.id}> vrátil role uživateli <@{user.id}>.",
            LogLevel.INFO,
            {
                "Uživatel": f"<@{user.id}>",
                "Provedl": f"<@{interaction.user.id}>",
                "Role": ", ".join(restored) or "—",
            },
        )

    @auth.command(name="purge_status", description="Status of the re-verification campaign")
    async def purge_status(self, interaction: discord.Interaction):
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()

        embed = discord.Embed(
            title="Stav re-verifikace",
            color=discord.Color.orange() if self.purge_in_progress else discord.Color.green(),
            timestamp=datetime.now(UTC),
        )
        if not self.purge_in_progress:
            stav = "✅ Nečinná"
        elif self.paused:
            stav = "⏸️ Pozastavená"
        else:
            stav = "🔄 Probíhá"
        embed.add_field(name="Stav", value=stav, inline=True)
        embed.add_field(name="Kampaň", value=self.campaign, inline=True)
        embed.add_field(name="Ve frontě", value=str(len(self.purge_queue)), inline=True)

        if self.purge_in_progress:
            embed.add_field(
                name="Vlna",
                value=(
                    f"č. **{self.wave_index + 1}**"
                    + (" (pilotní)" if self.wave_index == 0 else "")
                    + f"\nve vlně zbývá **{self.wave_remaining}**"
                    + f"\ndalší po **{WAVE_INTERVAL_HOURS:g} h**"
                ),
                inline=True,
            )
            if self.paused:
                embed.add_field(
                    name="Čeká na tebe",
                    value="`/auth campaign action:resume`\nnebo `action:stop`",
                    inline=True,
                )

        if self.db_pool is not None:
            try:
                restores = await ReverificationQueries.restore_stats(self.db_pool, self.campaign)
                notices = await ReverificationQueries.notice_stats(self.db_pool, self.campaign)
                optouts = await ReverificationQueries.optout_stats(self.db_pool, self.campaign)
                embed.add_field(
                    name="Vráceno",
                    value=(
                        f"SSO: **{restores.get('sso', 0)}**\n"
                        f"Host/Absolvent: **{restores.get('claim', 0)}**\n"
                        f"Ručně: **{restores.get('staff', 0)}**\n"
                        f"Čeká: **{restores.get('pending', 0)}**"
                    ),
                    inline=True,
                )
                embed.add_field(
                    name="Doručení",
                    value=(
                        f"DM: **{notices.get('dm', 0)}**\n"
                        f"Nedoručitelných: **{notices.get('unreachable', 0)}**"
                    ),
                    inline=True,
                )
                if optouts:
                    embed.add_field(
                        name="Místo ověření si vzali",
                        value="\n".join(f"{k}: **{v}**" for k, v in optouts.items()),
                        inline=True,
                    )
            except Exception as e:
                logger.warning(f"purge_status: statistiky se nepodařilo načíst: {e}")
                embed.add_field(name="Statistiky", value="⚠️ nedostupné", inline=False)

        if self.purge_in_progress and self.purge_queue:
            embed.add_field(
                name="Odhad dokončení",
                value=f"{estimate_purge_minutes(len(self.purge_queue))} min",
                inline=True,
            )

        await interaction.followup.send(embed=embed, ephemeral=True)

    @auth.command(name="campaign", description="Pause, resume or stop the re-verification")
    @app_commands.rename(akce="action")
    @app_commands.describe(akce="What to do with the running campaign")
    @app_commands.choices(
        akce=[
            app_commands.Choice(name="pause", value="pause"),
            app_commands.Choice(name="resume", value="resume"),
            app_commands.Choice(name="stop", value="stop"),
        ]
    )
    async def campaign_control(self, interaction: discord.Interaction, akce: str):
        """Control the running campaign.

        Exists because re-verification is the only bot operation that touches
        thousands of people at once. Without a brake it is an irreversible action.
        """
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()

        if not self.purge_in_progress:
            await interaction.followup.send(
                "Žádná kampaň teď neběží — není co ovládat.", ephemeral=True
            )
            return

        if akce == "pause":
            self.paused = True
            await self._persist_state(persist_wave=True)
            msg = (
                f"⏸️ Kampaň pozastavena. Ve frontě zůstává **{len(self.purge_queue)}** lidí, "
                "nikomu dalšímu se nic neodebere."
            )
            level, title = LogLevel.WARNING, "Re-verifikace pozastavena"

        elif akce == "resume":
            self.paused = False
            # The gap is measured from the last wave; a manual resume skips it.
            self.wave_started_at = None
            await self._persist_state(persist_wave=True)
            msg = (
                f"▶️ Kampaň pokračuje. Další vlna: **{wave_size_for(self.wave_index)}** lidí "
                f"z **{len(self.purge_queue)}** zbývajících."
            )
            level, title = LogLevel.WARNING, "Re-verifikace obnovena"

        else:  # stop
            zbylo = len(self.purge_queue)
            self.purge_in_progress = False
            self.purge_queue = []
            self.wave_remaining = 0
            self.paused = False
            await self._persist_state(finished=True, persist_wave=True)
            msg = (
                f"🛑 Kampaň ukončena. **{zbylo}** lidí ve frontě už osloveno nebude "
                "a ověření jim zůstává."
            )
            level, title = LogLevel.CRITICAL, "Re-verifikace ukončena"

        await interaction.followup.send(msg, ephemeral=True)
        await self._log_admin(
            title,
            f"<@{interaction.user.id}> — {msg}",
            level,
            {
                "Kampaň": self.campaign,
                "Provedl": f"<@{interaction.user.id}>",
                "Vlna": str(self.wave_index + 1),
                "Zbývá ve frontě": str(len(self.purge_queue)),
            },
        )

    @auth.command(
        name="remind_unreachable",
        description="Publicly remind users whose DM could not be delivered",
    )
    async def remind_unreachable(self, interaction: discord.Interaction):
        """Manually trigger the public reminder.

        Exists because of August 2026: the campaign ran with the old delivery and
        1 123 people got nothing. This is a way to reach them retroactively
        without rerunning the campaign.
        """
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()
        sent = await self.announce_unreachable()
        await interaction.followup.send(
            (
                f"Připomenuto **{sent}** lidem v <#{self.config.verification_channel_id}>."
                if sent
                else "Nikoho k připomenutí — buď všem prošlo DM, nebo už na serveru nejsou."
            ),
            ephemeral=True,
        )

    @auth.command(
        name="setup",
        description="Post the verification message with the VŠB SSO button",
    )
    async def setup_verification(self, interaction: discord.Interaction):
        """Post the SSO verification message (staff)."""
        from bot.services.service_loader import get_onboarding

        # The command group's default_permissions can be overridden per server in
        # the Discord UI, so the check is repeated here like in every other
        # /auth command.
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu.", ephemeral=True
            )
            return

        onboarding = get_onboarding()
        if not onboarding:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Verification Commands",
                    error=Exception("Onboarding service not available"),
                    context=f"setup_verification command by {interaction.user.id}",
                )
            return await interaction.response.send_message(
                "❌ Onboarding služba není dostupná.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)

        try:
            await onboarding.ensure_verification_message(self.bot)
            await self._log_admin(
                "Ověřovací zpráva vyvěšena",
                f"<@{interaction.user.id}> vyvěsil ověřovací zprávu.",
                LogLevel.SUCCESS,
                {
                    "Příkaz": "/auth setup",
                    "Provedl": f"<@{interaction.user.id}>",
                    "Kanál": f"<#{self.config.verification_channel_id}>",
                },
            )
            await interaction.followup.send("✅ Ověřovací zpráva vyvěšena", ephemeral=True)
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Verification Commands",
                    error=e,
                    context=f"setup_verification selhal — spustil {interaction.user.id}",
                )
            await interaction.followup.send(
                f"❌ Ověřovací zprávu se nepodařilo vyvěsit: {e}", ephemeral=True
            )


async def setup(bot):
    """Extension entry point; intentionally does nothing.

    ``AuthManagementCog`` needs ``db_pool``, ``config`` and ``embed_logger``,
    which are not available through a bare ``load_extension(bot)``. The cog is
    therefore created explicitly in ``service_loader.py``. This stub exists only so
    ``load_extension`` does not raise "no setup function"; it **does not add** the
    cog (that would register the commands twice).
    """
    logger.debug(
        "auth_management_cog.setup() zavolán přes load_extension; cog se načítá "
        "explicitně v service_loader.py, takže tohle je no-op."
    )
