"""
bot/services/auth_service.py
Fixed CAS Authentication Service - handles duplicate users and state management
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
import asyncpg
import discord

from bot.database.models.discord_profile import DiscordProfile
from bot.database.queries.cas_attributes_history_queries import CASAttributesHistoryQueries
from bot.database.queries.discord_profile_queries import DiscordProfileQueries
from bot.database.queries.discord_stats_queries import DiscordStatsQueries
from bot.database.queries.user_queries import UserQueries
from bot.database.queries.verification_audit_queries import VerificationAuditQueries
from bot.services.logging_service import EmbedLogger, LogLevel
from bot.utils.background import spawn
from bot.utils.config import Config

logger = logging.getLogger(__name__)


def _safe_str(val: str | None) -> str:
    return val if isinstance(val, str) else ""


def _account_age_days(dt: datetime | None) -> float | None:
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return round((datetime.now(UTC) - dt).total_seconds() / 86400.0, 2)


def _locale_str(value: Any) -> str | None:
    """discord.Locale (or anything) → plain string for both JSON and asyncpg."""
    if value is None:
        return None
    return str(value) or None


def _derive_country_code(cas_attrs: dict[str, Any], discord_locale: str | None) -> str | None:
    for key in ("c", "country", "schacCountryOfCitizenship", "schacHomeOrganizationCountry"):
        v = cas_attrs.get(key)
        if isinstance(v, str) and len(v) in (2, 3):
            return v.upper()
    if discord_locale and "-" in discord_locale:
        return discord_locale.split("-")[-1].upper()
    return None


def _first_ip_from_headers(headers: dict | None) -> str | None:
    if not headers:
        return None
    for key in ("X-Forwarded-For", "x-forwarded-for"):
        raw = headers.get(key)
        if raw:
            ip = raw.split(",")[0].strip()
            return ip
    for key in ("X-Real-IP", "x-real-ip"):
        raw = headers.get(key)
        if raw:
            return raw.strip()
    return None


class VerificationFailure(Exception):
    """A verification failure the user should get a clear message about.

    Carries `ref`, a short code the user sees on the error page and that also
    appears in the automatically created ticket. Thanks to it the user does not
    have to remember anything else: they copy the code, send it to the
    moderators, and the moderators use it to find exactly their case.
    """

    def __init__(self, message: str, *, ref: str, ticket_url: str | None = None):
        super().__init__(message)
        self.ref = ref
        self.ticket_url = ticket_url


def failure_ref() -> str:
    """A short code for one specific failure.

    Deliberately random, not an error fingerprint: the user does not care how
    many people have the same problem, only how to find **their own**. No
    confusable characters (0/O, 1/I/l), so it can be copied from a phone.
    """
    abeceda = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "VSB-" + "".join(secrets.choice(abeceda) for _ in range(6))


# Default TTL for a pending CAS auth state (minutes). VŠB CAS tickets are
# short-lived; 15 minutes is plenty for a user to complete the SSO login.
CAS_STATE_TTL_MINUTES = 15


def hash_state(state: str, discord_id: int | str, secret: str) -> str:
    """Deterministic, single-use-friendly hash for a pending CAS state.

    Mirrors the working gatekeeper pattern: ``sha256(state:discord_id:secret)``.
    The plaintext ``state`` travels in the CAS ``service`` URL; only the hash is
    persisted, so a DB leak does not reveal usable state tokens. Pure + testable.
    """
    return hashlib.sha256(f"{state}:{discord_id}:{secret}".encode()).hexdigest()


def is_state_expired(
    created_at: datetime,
    now: datetime | None = None,
    ttl_minutes: int = CAS_STATE_TTL_MINUTES,
) -> bool:
    """Return True when a pending state created at ``created_at`` has expired.

    Naive datetimes are treated as UTC (the codebase historically stored
    ``datetime.utcnow()`` naive). Pure + testable.
    """
    if now is None:
        now = datetime.now(UTC)
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now >= created_at + timedelta(minutes=ttl_minutes)


def state_is_usable(record: dict[str, Any] | None, now: datetime | None = None) -> bool:
    """Decide whether a pending-auth record may be consumed.

    A record is usable iff it exists, has not been marked ``used`` and has not
    expired. Pure + testable (the in-memory and DB paths both funnel through it).
    """
    if not record:
        return False
    if record.get("used"):
        return False
    created_at = record.get("timestamp") or record.get("created_at")
    if not isinstance(created_at, datetime):
        # No usable timestamp -> treat as expired/invalid rather than trusting it.
        return False
    return not is_state_expired(created_at, now=now)


# Anti-replay bookkeeping for redeemed CAS tickets. CAS tickets are
# single-use and expire server-side within seconds, so an entry older than
# USED_TICKET_TTL_S can no longer be replayed against CAS anyway.
USED_TICKET_TTL_S = 120
MAX_USED_TICKETS = 1000

# Hard cap for the in-memory pending_auths dict (anti-DoS).
MAX_PENDING_AUTHS = 5000


def trim_used_tickets(
    used: dict[str, float],
    now: float | None = None,
    ttl_s: int = USED_TICKET_TTL_S,
    max_size: int = MAX_USED_TICKETS,
) -> dict[str, float]:
    """Return ``used`` (ticket -> used-at epoch) trimmed to recent entries.

    Drops entries older than ``ttl_s`` once the dict exceeds ``max_size``; if
    still over the cap, evicts oldest-first. Never drops arbitrary entries
    (the previous ``list(set)[-500:]`` trim discarded random tickets — sets
    are unordered — opening replay-protection holes). Pure + testable.
    """
    if len(used) <= max_size:
        return used
    if now is None:
        now = time.time()
    cutoff = now - ttl_s
    trimmed = {t: ts for t, ts in used.items() if ts >= cutoff}
    if len(trimmed) > max_size:
        oldest_first = sorted(trimmed.items(), key=lambda kv: kv[1])
        trimmed = dict(oldest_first[len(trimmed) - max_size :])
    return trimmed


def prune_pending_auths(
    pending: dict[str, dict[str, Any]],
    now: datetime | None = None,
    max_size: int = MAX_PENDING_AUTHS,
) -> None:
    """Opportunistically prune the in-memory pending-auth dict, in place.

    Drops expired/used/invalid entries (via ``state_is_usable``); if the dict
    is still above ``max_size``, evicts oldest-first so an attacker hammering
    the auth entry point cannot grow memory unbounded. Pure + testable.
    """
    stale = [s for s, info in pending.items() if not state_is_usable(info, now=now)]
    for s in stale:
        del pending[s]
    overflow = len(pending) - max_size
    if overflow > 0:

        def _created(item):
            ts = item[1].get("timestamp") or item[1].get("created_at")
            if isinstance(ts, datetime):
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                return ts
            return datetime.min.replace(tzinfo=UTC)

        for s, _ in sorted(pending.items(), key=_created)[:overflow]:
            del pending[s]


# Affiliation/group markers that classify a CAS principal as teaching staff.
_TEACHER_AFFILIATIONS = ("employee", "faculty", "staff", "teacher")
_TEACHER_GROUPS = ("employees", "staff", "faculty", "teachers")

USER_TYPE_STUDENT = 0
USER_TYPE_TEACHER = 2


def classify_user_type(groups: Any, affiliations: Any) -> int:
    """Return USER_TYPE_TEACHER (2) or USER_TYPE_STUDENT (0) from CAS attrs.

    Tolerates ``None``/strings/lists. Pure + testable; the instance method
    ``determine_user_type`` delegates here so the logging side-effects stay out
    of the unit-testable core.
    """

    def _as_list(v: Any) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            return [p for p in (s.strip() for s in v.split(",")) if p]
        try:
            return [str(x) for x in v]
        except TypeError:
            return []

    for affiliation in _as_list(affiliations):
        if any(ta in affiliation.lower() for ta in _TEACHER_AFFILIATIONS):
            return USER_TYPE_TEACHER
    for group in _as_list(groups):
        if any(tg in group.lower() for tg in _TEACHER_GROUPS):
            return USER_TYPE_TEACHER
    return USER_TYPE_STUDENT


class AuthService:
    def __init__(self, bot: discord.Client, db_pool, embed_logger: EmbedLogger):
        self.bot = bot
        self.db_pool = db_pool
        self.config = Config()
        self.user_queries = UserQueries(db_pool)
        self.embed_logger = embed_logger

        self.cas_server_url = "https://www.sso.vsb.cz"
        self.cas_login_url = f"{self.cas_server_url}/login"
        self.cas_validate_url = f"{self.cas_server_url}/p3/serviceValidate"
        self.cas_logout_url = f"{self.cas_server_url}/logout"
        # Service string MUST be byte-identical on /login and /serviceValidate.
        # Registered with VŠB; overridable via env for staging without code change.
        self.service_url = os.getenv("CAS_SERVICE_URL", "https://sso.vsb-discord.cz/callback")

        # Secret used to derive persisted state hashes. Never derived from the
        # bot token: a leaked token must not also let anyone forge CAS states.
        # Without CAS_STATE_SECRET we use an ephemeral per-process secret, so
        # in-flight logins just won't survive a restart.
        self.state_secret = os.getenv("CAS_STATE_SECRET")
        if not self.state_secret:
            logger.error(
                "CAS_STATE_SECRET is not set — using an ephemeral CAS state "
                "secret; pending logins will not survive a restart."
            )
            self.state_secret = secrets.token_hex(32)

        # In-memory fallback state storage (used when DB pool is None, and as a
        # warm cache so the plaintext->hash mapping is available without a scan).
        # Persisted copy lives in cas_auth_state; survives restarts. Don't pop
        # until successful.
        self.pending_auths: dict[str, dict[str, Any]] = {}

        # Anti-replay for tickets (ticket -> used-at epoch). Kept in-memory:
        # CAS tickets are single-use and short-lived server-side, so a bounded
        # in-process dict is sufficient and avoids per-callback DB writes.
        # (Persisting these is a possible future hardening if the bot is ever
        # horizontally scaled.) Trimmed age-aware via trim_used_tickets.
        self.used_tickets: dict[str, float] = {}

        # Lazily ensure the cas_auth_state table exists (best-effort).
        self._schema_ready = False

    async def setup(self):
        """Initialize service and register commands"""
        await self.ensure_schema()
        await self.register_button_handlers()

        if self.embed_logger:
            await self.embed_logger.log_system_event(
                title="Auth Service Started",
                description="CAS authentication service initialized successfully",
                level=LogLevel.SUCCESS,
                fields=[
                    ("CAS Server", self.cas_server_url, True),
                    ("Service URL", self.service_url, True),
                    ("Validation URL", self.cas_validate_url, True),
                    ("Status", "🟢 Ready", True),
                ],
            )

    async def ensure_schema(self):
        """Create the cas_auth_state table if missing (best-effort, idempotent).

        Non-destructive: only CREATE TABLE/INDEX IF NOT EXISTS. Never touches the
        existing ``users`` table. Safe to call repeatedly.
        """
        if self._schema_ready:
            return
        if self.db_pool is None:
            logger.warning(
                "AuthService.ensure_schema: no DB pool, CAS state will be in-memory only"
            )
            return
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute("""
                    CREATE TABLE IF NOT EXISTS cas_auth_state (
                        state_hash  TEXT PRIMARY KEY,
                        discord_id  BIGINT NOT NULL,
                        meta        JSONB NOT NULL DEFAULT '{}'::jsonb,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
                        expires_at  TIMESTAMPTZ NOT NULL,
                        used        BOOLEAN NOT NULL DEFAULT FALSE
                    );
                    """)
                await conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_cas_auth_state_expires "
                    "ON cas_auth_state(expires_at);"
                )
            self._schema_ready = True
            logger.info("AuthService.ensure_schema: cas_auth_state ready")
        except Exception as e:
            # Don't block auth startup; we degrade to in-memory state.
            logger.warning(f"AuthService.ensure_schema failed (using in-memory state): {e}")

    async def register_button_handlers(self):
        """Register button interaction handler.

        Uses ``bot.add_listener`` (NOT ``@bot.event``) so we don't clobber other
        on_interaction handlers (e.g. OnboardingService role buttons). We only
        act on the ``auth_sso`` component and ignore everything else.
        """

        async def _on_interaction(interaction: discord.Interaction):
            try:
                if interaction.type != discord.InteractionType.component:
                    return
                if (interaction.data or {}).get("custom_id") == "auth_sso":
                    await self.handle_auth_button(interaction)
            except Exception as e:
                logger.exception(f"auth_sso on_interaction handler error: {e}")

        self.bot.add_listener(_on_interaction, "on_interaction")
        logger.info("AuthService: on_interaction listener registered (add_listener)")

    async def handle_auth_button(self, interaction: discord.Interaction):
        """Handle SSO authentication button click."""
        user_id = str(interaction.user.id)
        username = interaction.user.name

        # DB-down resilience: if we can't reach the database at all, generating a
        # state we cannot persist (and cannot validate on callback) would silently
        # fail later. Tell the user clearly instead.
        if self.db_pool is None:
            with contextlib.suppress(Exception):
                await interaction.response.send_message(
                    "⚠️ Ověření je dočasně nedostupné (výpadek databáze). "
                    "Zkus to prosím za chvíli.\n"
                    "Verification is temporarily unavailable (database outage). "
                    "Please try again shortly.",
                    ephemeral=True,
                )
            logger.warning("handle_auth_button: db_pool is None, refused auth start")
            return

        # Check if already verified (non-fatal: a transient read error should not
        # block a user who genuinely needs to verify).
        try:
            existing_user = await self.user_queries.get_user_by_id(int(user_id))
            if existing_user and existing_user.activity == 1:
                # The database says "verified", but does the user actually have the role?
                #
                # This used to reply "Již jsi ověřený!" without checking and stop.
                # That locked in two situations the user could not get out of on
                # their own:
                #   1. They left the server and came back. Discord removed their
                #      roles on leave, `users.activity` stayed 1, so they had no
                #      role and the only button that could grant it rejected them.
                #   2. Verification once "succeeded", but `assign_discord_role`
                #      failed (missing permissions, cold member cache). That function
                #      swallowed exceptions, so it looked like success.
                # In both cases only an admin could help. Now we fix it ourselves.
                member = interaction.guild.get_member(int(user_id)) if interaction.guild else None
                if member is not None and not self.member_has_sso_role(member):
                    obnoveno = await self.assign_discord_role(
                        str(user_id), int(getattr(existing_user, "type", 0) or 0)
                    )
                    await interaction.response.send_message(
                        (
                            "✅ Ověření máš pořád platné — jen ti chyběla role, tak jsem ti ji vrátil.\n"
                            "*You were still verified, only the role was missing. Restored.*"
                            if obnoveno
                            else "⚠️ Ověření máš platné, ale roli se mi nepodařilo vrátit. "
                            "Napiš prosím moderátorům.\n"
                            "*You are verified but the role could not be restored. "
                            "Please contact the moderators.*"
                        ),
                        ephemeral=True,
                    )
                    if self.embed_logger:
                        await self.embed_logger.log_custom(
                            service="Authentication",
                            title="Role vrácena ověřenému bez role",
                            description=(
                                f"<@{user_id}> byl v databázi ověřený, ale roli neměl "
                                "(nejspíš odešel a vrátil se). "
                                + ("Role vrácena." if obnoveno else "Vrácení SELHALO.")
                            ),
                            level=LogLevel.SUCCESS if obnoveno else LogLevel.ERROR,
                            fields={"Uživatel": f"<@{user_id}>", "Login": existing_user.login},
                            jen_web=True,
                        )
                    return

                await interaction.response.send_message(
                    "Již jsi ověřený! / You are already verified!", ephemeral=True
                )
                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="Authentication",
                        title="Repeated Verification Attempt",
                        description=f"User <@{user_id}> attempted verification but is already verified",
                        level=LogLevel.WARNING,
                        fields={
                            "User": f"<@{user_id}>",
                            "Username": username,
                            "Verified": "Yes",
                        },
                    )
                return
        except Exception as e:
            logger.warning(f"Error checking existing user: {e}")

        if self.embed_logger:
            await self.embed_logger.log_auth_start(user_id, username)

        # Collect Discord metadata
        acct_created = getattr(interaction.user, "created_at", None)
        discord_meta = {
            "id": user_id,
            "username": username,
            "global_name": getattr(interaction.user, "global_name", None),
            "discriminator": getattr(interaction.user, "discriminator", None),
            "account_created_at": (
                acct_created.isoformat() if isinstance(acct_created, datetime) else None
            ),
            "account_age_days_at_auth": _account_age_days(acct_created),
            # str(), not the enum: `interaction.locale` is a discord.Locale and
            # asyncpg rejects it ("expected str, got _EnumValue_Locale"). The failed
            # discord_profiles upsert then took down the FK under verification_audit
            # and discord_user_stats too: three warnings, one cause (2026-07-29).
            "interaction_locale": _locale_str(getattr(interaction, "locale", None)),
            "guild_locale": _locale_str(getattr(interaction, "guild_locale", None)),
        }

        cas_login_url = self.generate_cas_login_url(user_id, extra_meta=discord_meta)

        view = discord.ui.View()
        link_button = discord.ui.Button(
            label="Otevřít VSB SSO / Open VSB SSO",
            style=discord.ButtonStyle.link,
            url=cas_login_url,
            emoji="🔐",
        )
        view.add_item(link_button)

        await interaction.response.send_message(
            "Klikni na tlačítko pro otevření VSB SSO přihlášení:\n"
            "Click the button to open VSB SSO login:",
            view=view,
            ephemeral=True,
        )

    def generate_cas_login_url(
        self, discord_user_id: str, extra_meta: dict[str, Any] | None = None
    ) -> str:
        """Generate CAS login URL with service parameter & persist pending state.

        Persistence strategy:
          * Always store in-memory immediately (same-process callbacks work even
            if the DB write is in flight or fails).
          * Best-effort, fire-and-forget DB write to ``cas_auth_state`` so a bot
            restart between login and callback can still validate the state.
        Only the SHA-256 hash of the state is persisted; the plaintext lives only
        in the CAS service URL handed to the user.
        """
        # Opportunistic housekeeping. `prune_pending_auths` cleans the in-memory
        # dict, but **nobody cleaned the `cas_auth_state` table in the database**:
        # `cleanup_expired_auths()` exists but was never called, so expired rows
        # (with the Discord metadata of whoever logged in) piled up; in production
        # 514 of 515 rows were expired and had been there since June.
        #
        # No new loop hides behind this: cleanup is triggered from here, but at
        # most once an hour, so that not every login runs a DELETE.
        prune_pending_auths(self.pending_auths)
        self._maybe_schedule_state_cleanup()

        state = secrets.token_urlsafe(32)
        now = datetime.now(UTC)

        self.pending_auths[state] = {
            "discord_user_id": discord_user_id,
            "timestamp": now,
            "ip_address": None,
            "discord_meta": extra_meta or {},
            "used": False,
        }

        # Best-effort durable persistence (does not block URL generation).
        if self.db_pool is not None:
            try:
                spawn(self._persist_pending_state(state, discord_user_id, extra_meta or {}, now))
            except RuntimeError:
                # No running loop (e.g. called from sync test context) — in-memory
                # store above is still authoritative for this process.
                logger.debug("generate_cas_login_url: no running loop, skipped DB persist")

        if self.embed_logger:
            spawn(
                self.embed_logger.log_custom(
                    service="Authentication",
                    title="Auth URL Generated",
                    description="CAS login URL generated for user",
                    level=LogLevel.INFO,
                    fields={
                        "User": f"<@{discord_user_id}>",
                        "State Token": state[:8] + "…",
                        "CAS Server": self.cas_server_url,
                        "Service URL": self.service_url,
                        "Pending Auths": str(len(self.pending_auths)),
                    },
                    jen_web=True,
                )
            )

        # quote() is a no-op for token_urlsafe states but keeps the service
        # string byte-identical with validate_cas_ticket, which must quote.
        service_url_with_state = f"{self.service_url}?state={urllib.parse.quote(state, safe='')}"
        params = {"service": service_url_with_state}
        return f"{self.cas_login_url}?{urllib.parse.urlencode(params)}"

    # ------------------------------------------------------------------ #
    # Persisted CAS state (cas_auth_state) — survives restarts.
    # ------------------------------------------------------------------ #

    async def _persist_pending_state(
        self,
        state: str,
        discord_user_id: str,
        extra_meta: dict[str, Any],
        created_at: datetime,
    ) -> None:
        """Insert the hashed state into cas_auth_state (best-effort)."""
        if self.db_pool is None:
            return
        await self.ensure_schema()
        try:
            discord_id_int = int(discord_user_id)
        except (TypeError, ValueError):
            logger.warning(f"_persist_pending_state: non-int discord id {discord_user_id!r}")
            return
        state_hash = hash_state(state, discord_id_int, self.state_secret)
        expires_at = created_at + timedelta(minutes=CAS_STATE_TTL_MINUTES)
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO cas_auth_state
                        (state_hash, discord_id, meta, created_at, expires_at, used)
                    VALUES ($1, $2, $3::jsonb, $4, $5, FALSE)
                    ON CONFLICT (state_hash) DO NOTHING
                    """,
                    state_hash,
                    discord_id_int,
                    json.dumps(extra_meta or {}),
                    created_at,
                    expires_at,
                )
        except Exception as e:
            logger.warning(f"_persist_pending_state failed (in-memory still valid): {e}")

    async def _lookup_db_state(self, state: str) -> dict[str, Any] | None:
        """Find a usable (unexpired, unused) persisted state for ``state``.

        Reconstructs the hash per candidate row (we don't know discord_id until
        we match), mirroring the gatekeeper pattern. Returns an auth_info dict
        shaped like the in-memory record, or None.

        # TODO(perf): this is an O(n) scan over unexpired states. The state
        # token should embed discord_id so the hash can be reconstructed and
        # looked up O(1) by primary key. Follow-up only — changing the token
        # format requires migrating/draining in-flight states.
        """
        if self.db_pool is None:
            return None
        try:
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch("""
                    SELECT state_hash, discord_id, meta, created_at, used
                    FROM cas_auth_state
                    WHERE used = FALSE AND expires_at > now()
                    """)
        except Exception as e:
            logger.warning(f"_lookup_db_state query failed: {e}")
            return None

        for row in rows:
            candidate = hash_state(state, row["discord_id"], self.state_secret)
            if candidate == row["state_hash"]:
                meta = row["meta"]
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except Exception:
                        meta = {}
                return {
                    "discord_user_id": str(row["discord_id"]),
                    "timestamp": row["created_at"],
                    "discord_meta": meta or {},
                    "used": row["used"],
                    "_state_hash": row["state_hash"],
                    "_from_db": True,
                }
        return None

    async def _resolve_pending_state(self, state: str) -> dict[str, Any] | None:
        """Resolve a pending auth from memory first, then DB. Enforces TTL/used."""
        record = self.pending_auths.get(state)
        if state_is_usable(record):
            return record
        # Fall back to durable store (e.g. after a restart).
        db_record = await self._lookup_db_state(state)
        if state_is_usable(db_record):
            return db_record
        return None

    async def _consume_state(self, state: str, record: dict[str, Any]) -> None:
        """Single-use: mark the state consumed in both memory and DB."""
        self.pending_auths.pop(state, None)
        state_hash = record.get("_state_hash")
        if state_hash is None and self.db_pool is not None:
            # Best-effort: derive hash to mark used even if we matched in-memory.
            try:
                state_hash = hash_state(state, int(record["discord_user_id"]), self.state_secret)
            except Exception:
                state_hash = None
        if state_hash and self.db_pool is not None:
            try:
                async with self.db_pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE cas_auth_state SET used = TRUE WHERE state_hash = $1",
                        state_hash,
                    )
            except Exception as e:
                logger.warning(f"_consume_state: failed to mark used: {e}")

    async def cleanup_expired_states_db(self) -> None:
        """Delete expired/used persisted states (best-effort housekeeping)."""
        if self.db_pool is None:
            return
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM cas_auth_state WHERE used = TRUE OR expires_at < now()"
                )
        except Exception as e:
            logger.warning(f"cleanup_expired_states_db failed: {e}")

    # Channel where tickets for failed verifications are opened. Empty = disabled.
    VERIFY_TICKET_CHANNEL_ID = int(os.getenv("VERIFY_TICKET_CHANNEL_ID", "0") or "0")

    async def _open_failure_ticket(
        self,
        *,
        ref: str,
        discord_user_id: str,
        error: BaseException,
        login: str | None,
        client_ip: str | None,
    ) -> str | None:
        """Open a private thread for a failed verification. Returns its link, or None.

        Opened **only for real problems**, i.e. where we already know who it is.
        An expired link, a reused ticket or a crawler request never get here:
        they fail before the state is resolved, so they have no discord_id and
        this method is never called for them. That is intentional, not luck;
        otherwise the channel would drown in noise.

        Never raises: the ticket is extra help, not part of verification.
        """
        if not self.VERIFY_TICKET_CHANNEL_ID:
            return None
        try:
            channel = self.bot.get_channel(
                self.VERIFY_TICKET_CHANNEL_ID
            ) or await self.bot.fetch_channel(self.VERIFY_TICKET_CHANNEL_ID)
            if channel is None:
                return None

            thread = await channel.create_thread(
                name=f"Ověření selhalo — {ref}",
                type=discord.ChannelType.private_thread,
                invitable=False,
                auto_archive_duration=10080,
            )

            embed = discord.Embed(
                title=f"🔧 Ověření selhalo — `{ref}`",
                description=(
                    "Tenhle tiket vznikl sám, protože se někomu nepodařilo ověřit "
                    "z důvodu, který **není na jeho straně**."
                ),
                color=discord.Color.orange(),
                timestamp=datetime.now(UTC),
            )
            embed.add_field(name="Uživatel", value=f"<@{discord_user_id}>", inline=True)
            embed.add_field(name="Kód", value=f"`{ref}`", inline=True)
            embed.add_field(name="VŠB login", value=f"`{login or 'neznámý'}`", inline=True)
            embed.add_field(name="Typ chyby", value=f"`{type(error).__name__}`", inline=False)
            embed.add_field(name="Chyba", value=f"```{str(error)[:900]}```", inline=False)
            # Truncated IP only: enough to correlate with logs, no need for the full one.
            if client_ip:
                embed.add_field(
                    name="IP (zkrácená)", value=f"`{client_ip.rsplit('.', 1)[0]}.x`", inline=True
                )

            await thread.send(
                content=f"<@{discord_user_id}>",
                embed=embed,
                allowed_mentions=discord.AllowedMentions(users=True),
            )
            logger.info("Založen tiket %s k selhanému ověření uživatele %s", ref, discord_user_id)
            return thread.jump_url
        except Exception as e:
            logger.warning("Tiket k selhanému ověření (%s) se nepodařilo založit: %s", ref, e)
            return None

    async def process_cas_callback(
        self,
        ticket: str,
        state: str,
        client_ip: str | None = None,
        request_headers: dict | None = None,
    ) -> dict:
        """Process CAS callback - fixed to handle duplicates and preserve state."""
        # 0) Anti-replay: a CAS ticket may only be redeemed once.
        if ticket in self.used_tickets:
            if self.embed_logger:
                await self.embed_logger.log_auth_failure(
                    user_id="Unknown",
                    reason="Replayed CAS ticket",
                    error_details=f"Ticket '{ticket[:8]}…' was already used",
                )
            raise ValueError("Ticket already used")

        # 1) Resolve pending state from memory or the durable store (do NOT
        #    consume it yet). Enforces TTL + single-use.
        auth_info = await self._resolve_pending_state(state)
        if not auth_info:
            if self.embed_logger:
                await self.embed_logger.log_auth_failure(
                    user_id="Unknown",
                    reason="Invalid or expired state parameter",
                    error_details=(f"State '{state[:8]}…' not found / expired / already used"),
                )
            raise ValueError("Invalid state parameter")

        discord_user_id: str = auth_info["discord_user_id"]
        pending_started = auth_info.get("timestamp") or auth_info.get("created_at")
        ip_from_headers = _first_ip_from_headers(request_headers)
        login_ip = ip_from_headers or client_ip

        # tz-safe age calculation (timestamps may be aware (new) or naive (legacy)).
        auth_age_s = "unknown"
        if isinstance(pending_started, datetime):
            started = pending_started
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            auth_age_s = str((datetime.now(UTC) - started).total_seconds())

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Authentication",
                title="CAS Callback Received",
                description="Processing CAS callback for user",
                level=LogLevel.INFO,
                fields={
                    "User": f"<@{discord_user_id}>",
                    "Ticket": ticket[:8] + "…",
                    "State": state[:8] + "…",
                    "Auth Age (s)": auth_age_s,
                    "Client IP": login_ip or "unknown",
                },
                jen_web=True,
            )

        try:
            # 2) Validate the ticket with CAS. If this fails, do NOT burn the ticket/state.
            user_info = await self.validate_cas_ticket(ticket, state)

            # 3) Persist user & profiles/stats. Cast discord ID to int for BIGINT columns.
            await self.verify_user(
                discord_user_id=discord_user_id,
                user_info=user_info,
                discord_meta_from_auth=auth_info.get("discord_meta") or {},
                login_ip=login_ip,
            )

            # 4) Success path: now it's safe to consume the state (single-use,
            #    in memory AND in the durable store) and burn the ticket.
            await self._consume_state(state, auth_info)
            self.used_tickets[ticket] = time.time()
            # Age-aware trim: drops only stale (un-replayable) tickets, then
            # oldest-first — never arbitrary entries.
            self.used_tickets = trim_used_tickets(self.used_tickets)

            # 5) Audit: success
            try:
                v_audit = VerificationAuditQueries(self.db_pool)
                await v_audit.insert(
                    discord_id=int(discord_user_id),
                    login=user_info.get("uid", "unknown"),
                    cas_username=user_info.get("uid", "unknown"),
                    state_plaintext=state,
                    ticket_plaintext=ticket,
                    result="success",
                    error_message=None,
                )
            except Exception as e:
                logger.warning(f"Failed to insert verification_audit: {e}")

            # 6) Snapshot CAS attributes (helpful for investigations)
            try:
                cas_hist = CASAttributesHistoryQueries(self.db_pool)
                await cas_hist.insert_snapshot(
                    discord_id=int(discord_user_id),
                    login=user_info.get("uid", "unknown"),
                    attributes=user_info.get("attributes", {}),
                )
            except Exception as e:
                logger.warning(f"Failed to insert cas_attributes_history: {e}")

            # 7) Update seen/login stats
            try:
                stats_q = DiscordStatsQueries(self.db_pool)
                await stats_q.touch_seen(
                    int(discord_user_id),
                    last_login_ip=login_ip,
                    increment_login=True,
                )
            except Exception as e:
                logger.warning(f"Failed to update discord_user_stats: {e}")

            if self.embed_logger:
                await self.embed_logger.log_auth_success(discord_user_id, user_info)

            return {"discord_user_id": discord_user_id, "user_info": user_info}

        except Exception as e:
            # Failure path: keep state for safe retry; do NOT add ticket to used_tickets.
            logger.error(f"Auth processing failed: {e}")

            # Only a real problem gets here: the state is already resolved, so
            # **we know who it is**. An expired link, a reused ticket and a crawler
            # request all fail earlier and never reach this point, so we can open
            # a ticket here without flooding the channel with noise.
            ref = failure_ref()
            ticket_url = await self._open_failure_ticket(
                ref=ref,
                discord_user_id=str(discord_user_id),
                error=e,
                login=(locals().get("user_info") or {}).get("uid"),
                client_ip=login_ip,
            )

            # Audit: failure
            try:
                v_audit = VerificationAuditQueries(self.db_pool)
                await v_audit.insert(
                    discord_id=int(discord_user_id) if str(discord_user_id).isdigit() else None,
                    login="unknown",
                    cas_username="unknown",
                    state_plaintext=state,
                    ticket_plaintext=ticket,
                    result="failure",
                    error_message=str(e),
                )
            except Exception:
                pass

            # Rewrap so the error page can pick up both the code and the ticket link.
            # The original exception stays as the cause, so nothing is lost.
            raise VerificationFailure(str(e), ref=ref, ticket_url=ticket_url) from e

    async def validate_cas_ticket(self, ticket: str, state: str) -> dict:
        """Validate CAS ticket and parse user info."""
        # ``state`` is user-supplied here (callback query param) — quote it so
        # crafted values (&, =, #, …) cannot inject extra parameters into the
        # service string sent to CAS.
        service_url_with_state = f"{self.service_url}?state={urllib.parse.quote(state, safe='')}"
        params = {"ticket": ticket, "service": service_url_with_state}
        validate_url = f"{self.cas_validate_url}?{urllib.parse.urlencode(params)}"

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Authentication",
                title="CAS Ticket Validation",
                description="Validating CAS ticket with CAS server",
                level=LogLevel.INFO,
                fields={
                    "Validate URL": self.cas_validate_url,
                    "Service (w/ state)": service_url_with_state,
                },
                jen_web=True,
            )

        async with (
            aiohttp.ClientSession() as session,
            session.get(validate_url, timeout=15) as resp,
        ):
            xml_response = await resp.text()

        try:
            root = ET.fromstring(xml_response)
            ns = {"cas": "http://www.yale.edu/tp/cas"}
            success = root.find("cas:authenticationSuccess", ns)
            if success is None:
                failure = root.find("cas:authenticationFailure", ns)
                code = failure.attrib.get("code") if failure is not None else "UNKNOWN"
                msg = (
                    (failure.text or "").strip()
                    if failure is not None
                    else "CAS authentication failed"
                )
                raise Exception(f"{code}: {msg}")

            username = success.findtext("cas:user", default="", namespaces=ns)
            attributes = {}
            cas_attrs = success.find("cas:attributes", ns)
            if cas_attrs is not None:
                for child in cas_attrs:
                    tag = child.tag.split("}", 1)[-1]
                    attributes[tag] = (child.text or "").strip()

            if self.embed_logger:
                spawn(
                    self.embed_logger.log_custom(
                        service="Authentication",
                        title="CAS Response Parsed",
                        description="CAS v3 attributes parsed",
                        level=LogLevel.SUCCESS,
                        fields={
                            "Username": username,
                            "Attributes Found": str(len(attributes)),
                            "Email": attributes.get("mail", "not provided")[:80],
                            "Affiliations": attributes.get("eduPersonAffiliation", "n/a")[:120],
                        },
                        jen_web=True,
                    )
                )

            return {
                "uid": username,
                "login": username,
                "attributes": attributes,
                "mail": attributes.get("mail", ""),
                "givenName": attributes.get("givenName", ""),
                "sn": attributes.get("sn", ""),
                "cn": attributes.get("cn", ""),
                "groups": (
                    attributes.get("groups", "").split(",") if attributes.get("groups") else []
                ),
                "eduPersonAffiliation": (
                    attributes.get("eduPersonAffiliation", "").split(",")
                    if attributes.get("eduPersonAffiliation")
                    else []
                ),
            }

        except ET.ParseError as e:
            logger.error(f"Failed to parse CAS XML response: {e}")
            raise

    async def verify_user(
        self,
        discord_user_id: str,
        user_info: dict,
        discord_meta_from_auth: dict[str, Any],
        login_ip: str | None = None,
    ):
        """Save user with proper duplicate handling and type conversion."""
        # Always work with BIGINT-compatible integers for DB columns
        try:
            discord_user_id_int = int(discord_user_id)
        except ValueError as err:
            raise ValueError(
                f"Invalid discord_user_id (not an integer): {discord_user_id}"
            ) from err

        login = user_info.get("uid", "").lower()
        email = user_info.get("mail", "")
        first_name = user_info.get("givenName", "")
        last_name = user_info.get("sn", "")
        groups = user_info.get("groups", [])
        affiliations = user_info.get("eduPersonAffiliation", [])
        cas_attrs = user_info.get("attributes", {})
        user_type = self.determine_user_type(groups, affiliations)

        # Get member info (best-effort)
        member = None
        try:
            guild = self.bot.get_guild(int(self.config.guild_id))
            if guild:
                member = guild.get_member(discord_user_id_int)
        except Exception as e:
            logger.warning(f"Failed to get member {discord_user_id}: {e}")

        # Build/merge Discord metadata
        discord_meta = dict(discord_meta_from_auth or {})
        if member:
            if not discord_meta.get("username"):
                discord_meta["username"] = member.name
            discord_meta.setdefault("global_name", getattr(member, "global_name", None))
            discord_meta.setdefault("discriminator", getattr(member, "discriminator", None))
            if "account_created_at" not in discord_meta and getattr(member, "created_at", None):
                discord_meta["account_created_at"] = member.created_at.isoformat()
                discord_meta["account_age_days_at_auth"] = _account_age_days(member.created_at)

        country_code = _derive_country_code(cas_attrs, discord_meta.get("interaction_locale"))
        if country_code:
            discord_meta["country_code"] = country_code

        merged_attrs = dict(cas_attrs)
        merged_attrs["discord_meta"] = discord_meta

        # Upsert into users (id: BIGINT)
        async with self.db_pool.acquire() as conn:
            try:
                await conn.execute(
                    """
                    INSERT INTO users (id, login, activity, type, verification, real_name, attributes, verified_at)
                    VALUES ($1, $2, 1, $3, $4, $5, $6::jsonb, $7)
                    ON CONFLICT (login) DO UPDATE SET
                        id = EXCLUDED.id,
                        activity = 1,
                        type = EXCLUDED.type,
                        real_name = EXCLUDED.real_name,
                        attributes = EXCLUDED.attributes,
                        verified_at = EXCLUDED.verified_at
                    """,
                    discord_user_id_int,
                    login,
                    user_type,
                    self.generate_verification_code(),
                    f"{first_name} {last_name} ({email})".strip(),
                    json.dumps(merged_attrs),
                    datetime.utcnow(),
                )
                logger.info(
                    f"User {discord_user_id_int} with login {login} saved/updated successfully"
                )

            except asyncpg.UniqueViolationError as e:
                # Same Discord user used with a different login: switch the login to the new one
                if "users_pkey" in str(e) or "users_id_key" in str(e):
                    await conn.execute(
                        """
                        UPDATE users 
                        SET login = $1,
                            activity = 1,
                            type = $2,
                            real_name = $3,
                            attributes = $4::jsonb,
                            verified_at = $5
                        WHERE id = $6
                        """,
                        login,
                        user_type,
                        f"{first_name} {last_name} ({email})".strip(),
                        json.dumps(merged_attrs),
                        datetime.utcnow(),
                        discord_user_id_int,
                    )
                    logger.info(
                        f"Updated existing Discord user {discord_user_id_int} with new login {login}"
                    )
                else:
                    logger.error(f"Unexpected constraint violation: {e}")
                    raise

        # Assign Discord role (API calls are happy with string IDs)
        role_ok = await self.assign_discord_role(str(discord_user_id_int), user_type)
        if not role_ok:
            # Verification is stored in the database, but the role did not arrive.
            # This must be loud; otherwise the user has a "successful" verification
            # and zero access.
            logger.error("Ověření %s uloženo, ale roli se nepodařilo přiřadit", discord_user_id_int)
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Authentication",
                    error=Exception("Role se nepodařilo přiřadit po úspěšném ověření"),
                    context=f"discord_id={discord_user_id_int} login={login}",
                )

        # Re-verification: restore the roles the campaign removed. Since the
        # 2026-08 fix this is mostly a no-op (only Student/Teacher are removed,
        # which `assign_discord_role` above just restored), but backups from the
        # original campaign also contain all other roles, which must be restored
        # in full.
        try:
            from bot.cogs.auth_management_cog import AuthManagementCog

            guild = self.bot.get_guild(int(self.config.guild_id))
            if guild:
                member = guild.get_member(discord_user_id_int)
                if member:
                    cog = self.bot.get_cog(AuthManagementCog.__name__)
                    if cog is not None:
                        restored = await cog.restore_user_roles(member, via="sso")
                        if restored:
                            logger.info(
                                f"Vráceny role uživateli {discord_user_id_int} "
                                f"po re-verifikaci: {', '.join(restored)}"
                            )
                            if self.embed_logger:
                                await self.embed_logger.log_custom(
                                    service="Authentication",
                                    title="Role vráceny",
                                    description="Po úspěšné re-verifikaci byly vráceny role",
                                    level=LogLevel.SUCCESS,
                                    fields={
                                        "Uživatel": f"<@{discord_user_id_int}>",
                                        "Login": user_info.get("uid", "unknown"),
                                        "Role": ", ".join(restored)[:1024],
                                    },
                                    jen_web=True,
                                )
        except Exception as e:
            logger.warning(f"Kontrola/vrácení rolí pro {discord_user_id_int} selhalo: {e}")

        # Upsert discord_profiles (discord_id: BIGINT)
        try:
            prof_q = DiscordProfileQueries(self.db_pool)
            profile = DiscordProfile(
                discord_id=discord_user_id_int,
                username=discord_meta.get("username") or (member.name if member else "unknown"),
                global_name=discord_meta.get("global_name"),
                discriminator=discord_meta.get("discriminator"),
                # _locale_str here too: older in-flight states in memory may still
                # carry the enum, and one unsaved profile = FK failure in two tables.
                locale=_locale_str(
                    discord_meta.get("interaction_locale") or discord_meta.get("guild_locale")
                ),
                country_code=discord_meta.get("country_code"),
                account_created_at=getattr(member, "created_at", None) if member else None,
                account_age_days=discord_meta.get("account_age_days_at_auth"),
                is_bot=(
                    bool(getattr(member, "bot", False))
                    if member
                    else bool(discord_meta.get("is_bot", False))
                ),
                avatar_hash=(
                    getattr(getattr(member, "avatar", None), "key", None)
                    if member
                    else discord_meta.get("avatar_hash")
                ),
            )
            await prof_q.upsert(profile)
        except Exception as e:
            logger.warning(f"Failed to upsert discord_profiles: {e}")

        # Update discord_user_stats (discord_id: BIGINT)
        try:
            stats_q = DiscordStatsQueries(self.db_pool)
            await stats_q.touch_seen(
                discord_user_id_int,
                last_login_ip=login_ip,
                increment_login=True,
            )
        except Exception as e:
            logger.warning(f"Failed to update discord_user_stats: {e}")

        # Ensure economy stats row exists (user_id: BIGINT)
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO xp_stats(user_id, daily_xp, daily_xp_date) 
                    VALUES($1, 0, CURRENT_DATE)
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    discord_user_id_int,
                )
                logger.debug(f"Ensured economy stats for user {discord_user_id_int}")
        except Exception as e:
            logger.warning(f"Failed to initialize economy stats: {e}")

        # NOTE: success embed (log_auth_success) is emitted by the sole caller,
        # process_cas_callback — logging here too produced duplicate embeds.

        return {
            "discord_user_id": str(discord_user_id_int),
            "user_info": user_info,
        }

    def determine_user_type(self, groups: list, affiliations: list) -> int:
        """Determine if user is student (0) or teacher (2).

        Core classification lives in the pure ``classify_user_type`` (unit-tested
        without Discord/DB); this wrapper only adds the embed-log side-effects.
        """
        user_type = classify_user_type(groups, affiliations)

        if self.embed_logger:
            if user_type == USER_TYPE_TEACHER:
                title_desc = ("Teacher", "User classified as teacher based on CAS attributes")
                reason = "Matched teacher affiliation/group marker"
            else:
                title_desc = ("Student", "User classified as student (default)")
                reason = "No teacher indicators found"
            spawn(
                self.embed_logger.log_custom(
                    service="Authentication",
                    title="User Type Determined",
                    description=title_desc[1],
                    level=LogLevel.INFO,
                    fields={"Type": title_desc[0], "Reason": reason},
                    jen_web=True,
                )
            )
        return user_type

    async def assign_discord_role(self, discord_user_id: str, user_type: int) -> bool:
        """Assign the user a role by type. Returns whether it succeeded.

        The return value matters: this function used to **swallow all
        exceptions** and return nothing, so `verify_user` finished as a success
        even when the user did not get the role (missing permissions, cold
        member cache). The user got "verification complete", had `activity = 1`
        in the database, but could not see anything on the server, and the next
        attempt was rejected by the button with "Již jsi ověřený!". They could
        not get out of it without an admin.
        """
        try:
            gid = int(self.config.guild_id)
        except (TypeError, ValueError):
            gid = self.config.guild_id

        guild = self.bot.get_guild(gid)
        if not guild:
            logger.error(f"Guild {self.config.guild_id} not found")
            return False

        member = guild.get_member(int(discord_user_id))
        if not member:
            logger.error(f"Member {discord_user_id} not found in guild")
            return False

        role_id = self.config.teacher_role_id if user_type == 2 else self.config.student_role_id
        role_name = "Teacher" if user_type == 2 else "Student"

        role = guild.get_role(role_id)
        if not role:
            logger.error(f"Role {role_id} not found")
            return False

        try:
            await member.add_roles(role)
            logger.info(f"Added role {role.name} to user {discord_user_id}")
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Role Management",
                    title="Role Assigned",
                    description="Successfully assigned role to verified user",
                    level=LogLevel.SUCCESS,
                    fields={
                        "User": f"<@{discord_user_id}>",
                        "Role": role.name,
                        "Type": role_name,
                        "Role ID": str(role_id),
                        "Guild": guild.name,
                    },
                    jen_web=True,
                )
        except discord.Forbidden:
            logger.error("Missing permission to assign role")
            return False
        except Exception as e:
            logger.error(f"Failed to assign role: {e}")
            return False
        return True

    def member_has_sso_role(self, member: discord.Member) -> bool:
        """Does the member actually have the role that verification grants?

        The source of truth for verification is the row in `users`, but the
        source of truth for **access** is Discord. When the two diverge, Discord
        wins: a user without the role simply cannot see anything, whatever the
        database thinks.
        """
        try:
            managed = {
                int(getattr(self.config, "student_role_id", 0) or 0),
                int(getattr(self.config, "teacher_role_id", 0) or 0),
            }
            managed.discard(0)
            return any(r.id in managed for r in getattr(member, "roles", []))
        except Exception:  # better to offer the fix than to block it by mistake
            return False

    def generate_verification_code(self) -> str:
        """Generate random verification code."""
        return secrets.token_urlsafe(8)[:8]

    # Maximum frequency of the expired-state cleanup in the database.
    STATE_CLEANUP_INTERVAL_S = 3600.0

    def _maybe_schedule_state_cleanup(self) -> None:
        """Run the `cas_auth_state` cleanup if an hour has passed since the last one.

        Fire-and-forget with a stored reference; without it the GC may collect
        the task mid-work. Never raises into the login path: uncleaned rows are
        a nuisance, a failed login is a bug.
        """
        try:
            now = time.monotonic()
            last = getattr(self, "_last_state_cleanup", None)
            # `None` (not 0.0) as the sentinel: on Linux `time.monotonic()` counts
            # from machine boot, so shortly after boot it is a small number and a
            # comparison against zero would always skip cleanup in the first hour
            # after a restart.
            if last is not None and (now - last) < self.STATE_CLEANUP_INTERVAL_S:
                return
            self._last_state_cleanup = now
            self._state_cleanup_task = asyncio.create_task(self.cleanup_expired_states_db())
        except Exception as e:
            logger.debug("Úklid cas_auth_state se nepodařilo naplánovat: %s", e)

    async def cleanup_expired_auths(self):
        """Clean up expired authentication attempts (older than 1 hour).

        Tolerant of both tz-aware (new) and naive (legacy) timestamps. Also runs
        durable-store housekeeping.
        """
        cutoff_time = datetime.now(UTC) - timedelta(hours=1)

        def _expired(info: dict[str, Any]) -> bool:
            ts = info.get("timestamp")
            if not isinstance(ts, datetime):
                return True
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            return ts < cutoff_time

        expired_states = [s for s, info in self.pending_auths.items() if _expired(info)]
        for s in expired_states:
            del self.pending_auths[s]

        # Durable-store housekeeping (best-effort, no-op when DB down).
        await self.cleanup_expired_states_db()

        if expired_states and self.embed_logger:
            await self.embed_logger.log_custom(
                service="Authentication",
                title="Expired Auth Cleanup",
                description="Cleaned up expired authentication attempts",
                level=LogLevel.INFO,
                fields={
                    "Expired Sessions": str(len(expired_states)),
                    "Active Sessions": str(len(self.pending_auths)),
                    "Cutoff Age": "1 hour",
                },
            )
