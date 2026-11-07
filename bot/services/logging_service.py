"""
bot/services/logging_service.py
Centralized logging service with Discord embeds for admin monitoring
Enhanced with comprehensive logging capabilities
"""

import asyncio
import contextlib
import hashlib
import logging
import os
import time
import traceback
from datetime import datetime
from enum import Enum
from typing import Any

import discord
from discord import Color, Embed

logger = logging.getLogger(__name__)


def _env_flag(name: str, default: bool = True) -> bool:
    """Parse a boolean environment flag (1/true/yes/on/ano => True)."""
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "ano", "y")


from bot.services.incident_service import IncidentQueries, IncidentTracker  # noqa: E402
from bot.services.incident_service import fingerprint as incident_fingerprint  # noqa: E402

# Separate logger for events that are not sent to Discord. It has its own name
# so the web can filter them in `bot_logs` as "what used to go to Discord".
_web_only_logger = logging.getLogger("bot.log.web_only")

# Default TTL (seconds) for the dedup window.
DEFAULT_DEDUP_TTL = 30.0
# Default interval (seconds) for the periodic aggregation flush loop.
DEFAULT_FLUSH_INTERVAL = 15 * 60


class LogLevel(Enum):
    """Log level colors and emojis"""

    INFO = (Color.blue(), "ℹ️")
    SUCCESS = (Color.green(), "✅")
    WARNING = (Color.orange(), "⚠️")
    ERROR = (Color.red(), "❌")
    CRITICAL = (Color.dark_red(), "🚨")
    AUTH = (Color.purple(), "🔒")
    SECURITY = (Color.dark_red(), "🛡️")
    PERFORMANCE = (Color.gold(), "⚡")
    DATABASE = (Color.teal(), "🗄️")
    SYSTEM = (Color.greyple(), "🔧")


class LogCategory(Enum):
    """
    Categories for different services.

    Each category maps to a dedicated thread inside the admin log channel
    (EmbedLogger v2). The value is used as the thread name.

    The first block is the v2 canonical set required by the new threaded
    logging design. The second block is kept for backwards compatibility with
    any existing imports/usages of the original enum members.
    """

    # --- v2 canonical categories (one thread each) ---
    STARTUP = "Startup"
    AUTH = "Authentication"
    MODERATION = "Moderation"
    AI = "AI Service"
    ECONOMY = "Economy"
    MEMBER = "Member"
    SECURITY = "Security"
    ERROR = "Error"
    SYSTEM = "System"
    # Server events (message delete/edit, member join/leave/update, voice)
    # emitted by ServerLogCog — one dedicated thread instead of the root channel.
    SERVER = "Server Events"

    # --- legacy members kept for backwards compatibility ---
    DATABASE = "Database"
    USER = "User Action"
    WEB = "Web Server"
    COMMAND = "Command"


# --------------------------------------------------------------------------- #
# Pure helper logic (no Discord / async) — fully unit-testable.
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# What belongs in Discord and what is enough on the web
# --------------------------------------------------------------------------- #

# Levels that need human attention right now - these always go to Discord.
ATTENTION_LEVELS = frozenset({"WARNING", "ERROR", "CRITICAL", "SECURITY"})

# Categories where even an informational record belongs in front of people:
# moderation actions, verification management, security and bot startup.
# Low volume, high value.
ATTENTION_CATEGORIES = frozenset({"SECURITY", "MODERATION", "AUTH", "STARTUP", "ERROR"})

# Profiles. `full` = behavior until 2026-08 (everything goes to Discord).
LOG_PROFILES = ("full", "essential", "minimal")


def discord_log_policy(category: "LogCategory", level: "LogLevel", profile: str) -> bool:
    """Should this record go to Discord? Pure function, fully testable.

    Since the web (`/administrace/logy`) reads `bot_logs` directly from Postgres,
    Discord is secondary storage - and the most expensive one we have: it has
    rate limits and searching it is painful. So only what someone has to
    *react to* belongs in Discord; history and search belong on the web.

    * ``full``      - everything (original behavior)
    * ``essential`` - default: warnings and above + categories needing attention
    * ``minimal``   - only errors and security

    Whatever does not get through is not lost: the caller logs it via
    ``logging``, from where the sink carries it to `bot_logs` and the web shows it.
    """
    prof = (profile or "essential").strip().lower()
    if prof not in LOG_PROFILES:
        prof = "essential"

    level_name = getattr(level, "name", str(level))
    category_name = getattr(category, "name", str(category))

    if prof == "full":
        return True

    if prof == "minimal":
        return level_name in {"ERROR", "CRITICAL", "SECURITY"}

    return level_name in ATTENTION_LEVELS or category_name in ATTENTION_CATEGORIES


def infer_category(service: str | None) -> LogCategory:
    """
    Derive a :class:`LogCategory` from a free-form ``service`` string used by
    the legacy ``log_custom(service, ...)`` call sites.

    Mapping rules (case-insensitive, longest/most-specific wins):

      * starts with "AI"                                  -> AI
      * "Smart Moderation"/"AI Moderation"/"Moderation"   -> MODERATION
      * "Bot Startup"/"Onboarding"/"Config Validator"/
        "Bot Status"                                      -> STARTUP
      * starts with "Auth" or "Verification"              -> AUTH
      * "Economy"/"Shop"/"Casino"                         -> ECONOMY
      * "Web Server"                                      -> SECURITY
      * "Member"                                          -> MEMBER
      * anything else                                     -> SYSTEM
    """
    if not service:
        return LogCategory.SYSTEM

    s = service.strip()
    low = s.lower()

    # AI* (e.g. "AI", "AI Service", "AI Chat") — but "AI Moderation" is moderation.
    if low in ("ai moderation", "smart moderation", "moderation"):
        return LogCategory.MODERATION
    if low.startswith("ai"):
        return LogCategory.AI
    if low in ("bot startup", "onboarding", "config validator", "bot status"):
        return LogCategory.STARTUP
    if low.startswith("auth") or low.startswith("verification"):
        return LogCategory.AUTH
    if low in ("economy", "shop", "casino"):
        return LogCategory.ECONOMY
    if low == "web server":
        return LogCategory.SECURITY
    if low.startswith("member"):
        return LogCategory.MEMBER
    return LogCategory.SYSTEM


def _normalize_fields(
    fields: list[tuple] | dict[str, Any] | None,
) -> tuple[tuple[str, str], ...]:
    """Normalize fields into a sorted, hashable tuple of (name, value) pairs."""
    if not fields:
        return ()

    pairs: list[tuple[str, str]] = []
    if isinstance(fields, dict):
        for k, v in fields.items():
            pairs.append((str(k), str(v)))
    else:
        for field in fields:
            try:
                name = str(field[0])
                value = str(field[1]) if len(field) > 1 else ""
            except Exception:
                continue
            pairs.append((name, value))

    return tuple(sorted(pairs))


def compute_dedup_key(
    category: LogCategory,
    title: str,
    fields: list[tuple] | dict[str, Any] | None = None,
    dedup_key: str | None = None,
) -> str:
    """
    Build a stable dedup key. If ``dedup_key`` is provided it is used verbatim
    (prefixed with the category to keep per-category isolation); otherwise a
    hash of (category, title, sorted-fields) is used.
    """
    if dedup_key is not None:
        return f"{category.name}:{dedup_key}"

    norm = _normalize_fields(fields)
    payload = repr((category.name, title or "", norm))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return f"{category.name}:{digest}"


class _DedupCache:
    """
    Tiny TTL cache for duplicate suppression. ``is_duplicate`` returns True if
    the key was seen within ``ttl`` seconds; otherwise records it and returns
    False. Time source is injectable for deterministic testing.
    """

    def __init__(self, ttl: float = DEFAULT_DEDUP_TTL, time_func=time.monotonic):
        self.ttl = float(ttl)
        self._time = time_func
        self._seen: dict[str, float] = {}

    def _prune(self, now: float) -> None:
        expired = [k for k, t in self._seen.items() if (now - t) >= self.ttl]
        for k in expired:
            self._seen.pop(k, None)

    def is_duplicate(self, key: str) -> bool:
        now = self._time()
        self._prune(now)
        last = self._seen.get(key)
        if last is not None and (now - last) < self.ttl:
            return True
        self._seen[key] = now
        return False

    def clear(self) -> None:
        self._seen.clear()


class _CounterStore:
    """
    In-memory per-(category, metric) counters for high-frequency event
    aggregation. Pure logic, no Discord. Used by ``bump`` / ``flush_summary``.
    """

    def __init__(self):
        # { category_name: { metric: count } }
        self._counters: dict[str, dict[str, int]] = {}

    def bump(self, category: LogCategory, metric: str, n: int = 1) -> int:
        cat = self._counters.setdefault(category.name, {})
        cat[metric] = cat.get(metric, 0) + int(n)
        return cat[metric]

    def snapshot(self, category: LogCategory) -> dict[str, int]:
        return dict(self._counters.get(category.name, {}))

    def reset(self, category: LogCategory) -> dict[str, int]:
        """Return current counters for the category and zero them out."""
        snap = self.snapshot(category)
        self._counters[category.name] = {}
        return snap

    def is_empty(self, category: LogCategory) -> bool:
        return not self._counters.get(category.name)


class EmbedLogger:
    """Enhanced embed logger with comprehensive monitoring capabilities"""

    def __init__(self, bot: discord.Client, admin_channel_id: int):
        self.bot = bot
        self.admin_channel_id = int(admin_channel_id)
        self.admin_channel: discord.TextChannel | discord.Thread | None = None
        self.pending_embeds: dict[str, discord.Message] = {}
        self._setup_done: bool = False
        self._setup_attempted: bool = False
        self._retry_task: asyncio.Task | None = None

        # Statistics tracking
        self.stats = {
            "logs_sent": 0,
            "logs_failed": 0,
            "logs_by_level": {level.name: 0 for level in LogLevel},
            "logs_by_service": {},
            "start_time": datetime.utcnow(),
        }

        # Rate limiting to prevent spam
        self.rate_limit = {"messages": [], "max_per_minute": 30, "similar_message_cache": {}}

        # ----------------------- EmbedLogger v2 state ----------------------- #
        # Whether to use per-category threads (graceful fallback to main chan).
        # Threads disabled: thirteen threads meant thirteen places to watch, and
        # five of them had been dead for two months. After tightening the policy
        # ~45 messages a day remain, which read better in one channel than split.
        # The switch stays in case this should come back.
        self.use_threads: bool = _env_flag("LOG_USE_THREADS", default=False)
        # Cache of category -> Thread object (resolved lazily / on first use).
        self._threads: dict[LogCategory, discord.Thread] = {}
        # Persisted thread ids loaded from DB on setup ({category_name: thread_id}).
        self._persisted_thread_ids: dict[str, int] = {}
        # Whether persisted ids have been loaded yet. Logs can fire BEFORE
        # setup()/_ensure_threads runs, so loading is also done lazily.
        self._persisted_loaded: bool = False
        # Lock guarding the one-time persisted-id load (concurrent early logs
        # must not all enter the DB load path at once).
        self._persisted_load_lock: asyncio.Lock | None = None
        # Per-category locks to serialize lazy thread creation (avoid double-create
        # / 429 bursts when several logs for the same category race).
        self._thread_locks: dict[LogCategory, asyncio.Lock] = {}
        # One-time guard so the "missing Create Public Threads permission" hint is
        # only logged once instead of on every failed category.
        self._forbidden_warned: bool = False
        # TTL dedup cache.
        self._dedup = _DedupCache(ttl=float(os.getenv("LOG_DEDUP_TTL", DEFAULT_DEDUP_TTL)))
        # Self-updating status messages keyed by an arbitrary string.
        # { key: (channel_or_thread, message_id) }
        self._status_messages: dict[str, tuple[Any, int]] = {}
        # Aggregation counters.
        self._counters = _CounterStore()
        # Periodic flush loop task + its configuration.
        self._flush_task: asyncio.Task | None = None
        self._flush_interval: float = float(os.getenv("LOG_FLUSH_INTERVAL", DEFAULT_FLUSH_INTERVAL))
        # Registered periodic flush jobs: list of (category, key, title).
        self._flush_jobs: list[tuple[LogCategory, str, str]] = []
        # How much we let through to Discord - see discord_log_policy.
        self.log_profile: str = os.getenv("DISCORD_LOG_PROFILE", "essential")
        # Run panel state - filled during startup as services come up.
        self._beh_stav: dict[str, Any] = {}
        # The overview panel can be turned off if it gets in the way. On by
        # default - it replaces 1,670 messages a day, it does not add to them.
        self._panel_prehled: bool = _env_flag("LOG_PANEL_PREHLED", default=True)
        # How often the overview panel is redrawn. Separate from `flush_interval`,
        # because that one is 15 min and the panel should be fresher.
        self._panel_interval: float = float(os.getenv("LOG_PANEL_INTERVAL", "300") or "300")
        # Tracking of repeated errors -> automatic incidents.
        self._incidents = IncidentTracker(
            threshold=int(os.getenv("INCIDENT_THRESHOLD", "5") or "5"),
            window_s=float(os.getenv("INCIDENT_WINDOW_S", "600") or "600"),
            cooldown_s=float(os.getenv("INCIDENT_COOLDOWN_S", "3600") or "3600"),
        )

    def _db_pool(self):
        """Pool from database_service, or None. The import is lazy because of cycles."""
        try:
            from bot.database.database_service import database_service

            return database_service.pool
        except Exception:
            return None

    async def _persist_incident(
        self,
        fp: str,
        *,
        service: str,
        error_type: str,
        message: str,
        context: str | None,
        alerted: bool,
    ) -> None:
        try:
            await IncidentQueries.touch(
                self._db_pool(),
                fp,
                service=service,
                error_type=error_type,
                message=message,
                context=context,
                alerted=alerted,
            )
        except Exception as e:
            logger.debug("Incident %s se nezapsal: %s", fp, e)

    async def _raise_incident(self, fp: str, service: str, error_type: str, error_msg: str) -> None:
        """Alert about a repeated error - with a ping to admins.

        Called only after the threshold is exceeded, so the ping is not spam. Never
        raises: an incident is diagnostics, not a feature the bot may crash over.
        """
        try:
            embed = self._create_base_embed(
                title="🎫 Incident: chyba se opakuje",
                description=(
                    f"**{service}** hlásí `{error_type}` opakovaně "
                    f"({self._incidents.threshold}× za "
                    f"{int(self._incidents.window_s // 60)} min). "
                    "Tohle už není náhoda."
                ),
                level=LogLevel.CRITICAL,
            )
            self._add_fields_to_embed(
                embed,
                {
                    "Incident": f"`{fp}`",
                    "Služba": service,
                    "Typ": f"`{error_type}`",
                    "Chyba": f"```{error_msg[:400]}```",
                    "Ticho do": f"{int(self._incidents.cooldown_s // 60)} min",
                },
            )

            admin_role_id = getattr(getattr(self.bot, "config", None), "admin_role_id", 0)
            content = f"<@&{admin_role_id}>" if admin_role_id else None

            target = await self._target_for_async(LogCategory.ERROR)
            if target is None:
                return
            await target.send(
                content=content,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(roles=True),
            )
            logger.warning("Založen incident %s (%s / %s)", fp, service, error_type)
        except Exception as e:
            logger.debug("Upozornění na incident %s se neodeslalo: %s", fp, e)

    def _allowed_in_discord(
        self, category: LogCategory, level: LogLevel, title: str, description: str
    ) -> bool:
        """Does the record go to Discord? If not, redirect it to `bot_logs`.

        A dropped record is forwarded via standard ``logging``, from where
        ``bot_log_sink`` stores it in the database and the web shows it. "Not
        going to Discord" therefore never means "gone".
        """
        if discord_log_policy(category, level, self.log_profile):
            return True
        _web_only_logger.info(
            "[%s] %s — %s",
            getattr(category, "value", category),
            title,
            (description or "").replace("\n", " ")[:500],
        )
        return False

    async def _resolve_channel(self) -> discord.TextChannel | discord.Thread | None:
        """Resolve the admin channel reliably via API with cache fallback."""
        try:
            chan = await self.bot.fetch_channel(self.admin_channel_id)
            if isinstance(chan, (discord.TextChannel, discord.Thread)):
                return chan
        except Exception:
            pass
        chan = self.bot.get_channel(self.admin_channel_id)
        if isinstance(chan, (discord.TextChannel, discord.Thread)):
            return chan
        return None

    async def setup(self) -> bool:
        """
        Initialize the logging channel.
        Safe to call multiple times; it will re-try if the channel is not yet resolvable.
        """
        self._setup_attempted = True
        self.admin_channel = await self._resolve_channel()

        if not self.admin_channel:
            logger.error(
                f"Admin log channel {self.admin_channel_id} not found (yet). Will retry once after ready."
            )
            if not self._retry_task:
                self._retry_task = asyncio.create_task(self._delayed_retry())
            return False

        self._setup_done = True

        # v2: ensure per-category threads (graceful: failures fall back to main).
        await self._ensure_threads()
        # v2: start the periodic aggregation flush loop.
        self._start_flush_loop()

        await self.log_system_event(
            title="🚀 Enhanced Logging System Started",
            description="Comprehensive admin logging system initialized and ready",
            level=LogLevel.SUCCESS,
            fields=[
                ("Version", "3.0.0", True),
                ("Environment", "Production", True),
                ("Channel ID", str(self.admin_channel_id), True),
                ("Features", "Real-time monitoring, Error tracking, Performance metrics", False),
                ("Log Levels", f"{len(LogLevel)} levels available", True),
                ("Status", "🟢 Fully Operational", True),
            ],
        )
        return True

    async def _delayed_retry(self):
        """Retry channel resolution once after a short delay (post-ready)."""
        try:
            await self.bot.wait_until_ready()
            await asyncio.sleep(2)
            self.admin_channel = await self._resolve_channel()
            if self.admin_channel:
                self._setup_done = True
                logger.info(f"Admin log channel {self.admin_channel_id} resolved on retry.")
                await self._ensure_threads()
                self._start_flush_loop()
                await self.log_system_event(
                    title="🟢 Logger Reconnected",
                    description="Admin log channel resolved after retry",
                    level=LogLevel.SUCCESS,
                    fields=[
                        ("Channel", f"<#{self.admin_channel_id}>", True),
                        ("Retry Successful", "✅ Yes", True),
                    ],
                )
            else:
                logger.error(
                    f"Admin log channel {self.admin_channel_id} still not found after retry."
                )
        except Exception as e:
            logger.exception(f"Logger delayed retry failed: {e}")

    def _should_rate_limit(self, content_hash: str) -> bool:
        """Check if message should be rate limited"""
        now = datetime.utcnow()

        # Clean old messages (older than 1 minute)
        self.rate_limit["messages"] = [
            msg_time
            for msg_time in self.rate_limit["messages"]
            if (now - msg_time).total_seconds() < 60
        ]

        # Prune stale similar-message entries (older than the dedup window) —
        # the cache would otherwise grow without bound.
        self.rate_limit["similar_message_cache"] = {
            msg_hash: sent_at
            for msg_hash, sent_at in self.rate_limit["similar_message_cache"].items()
            if (now - sent_at).total_seconds() < 10
        }

        # Check rate limit
        if len(self.rate_limit["messages"]) >= self.rate_limit["max_per_minute"]:
            return True

        # Check for similar messages (prevent spam)
        if content_hash in self.rate_limit["similar_message_cache"]:
            last_sent = self.rate_limit["similar_message_cache"][content_hash]
            if (now - last_sent).total_seconds() < 10:  # Same message within 10 seconds
                return True

        # Record this message
        self.rate_limit["messages"].append(now)
        self.rate_limit["similar_message_cache"][content_hash] = now

        return False

    async def _safe_send(
        self, embed: Embed, content_hash: str | None = None
    ) -> discord.Message | None:
        """
        Send embed if channel is ready and rate limiting allows.
        """
        if not self._setup_done and self._setup_attempted and not self.admin_channel:
            self.admin_channel = await self._resolve_channel()
            if self.admin_channel:
                self._setup_done = True

        if not self.admin_channel:
            return None

        # Rate limiting check
        if content_hash and self._should_rate_limit(content_hash):
            logger.debug("Rate limiting admin log message")
            return None

        try:
            message = await self.admin_channel.send(embed=embed)
            self.stats["logs_sent"] += 1
            return message
        except discord.HTTPException as e:
            if e.status == 429:  # Rate limited by Discord
                logger.warning("Discord rate limited admin logging")
            else:
                logger.debug(f"Failed to send admin embed: {e}")
            self.stats["logs_failed"] += 1
        except Exception as e:
            logger.debug(f"Failed to send admin embed: {e}")
            self.stats["logs_failed"] += 1

        return None

    # --------------------------------------------------------------------- #
    # EmbedLogger v2 — threads, dedup, self-updating status, aggregation
    # --------------------------------------------------------------------- #

    @staticmethod
    def _get_pool():
        """
        Best-effort access to the shared asyncpg pool for thread-id persistence.

        Imported lazily so the logging service has no hard import-time dependency
        on the database layer (keeps unit tests and DB-less boots working). Returns
        ``None`` if the database service / pool is unavailable.
        """
        try:
            from bot.database.database_service import database_service

            return getattr(database_service, "pool", None)
        except Exception:
            return None

    async def _ensure_threads(self) -> None:
        """
        Prepare per-category threading WITHOUT creating any threads up front.

        Threads are created *lazily* on the first log of each category (see
        :meth:`_get_thread_for`). This spreads ``create_thread`` calls over time
        instead of firing all 9 at once during startup, which previously caused
        Discord 429 rate-limit bursts and silent fallback to the root channel.

        Here we only:
          * ensure the persistence table exists, and
          * load any previously persisted thread ids so existing threads are
            reused after a restart (no recreation, no duplicates, no 429).

        Fully graceful: if threads are disabled, the channel cannot host threads,
        or the DB is unavailable, categories simply fall back to the main channel.
        """
        if not self.use_threads:
            return

        channel = self.admin_channel
        # Threads can only be created from a TextChannel (not from a Thread,
        # ForumChannel, DM, etc.). Anything else -> graceful fallback.
        # Duck-typed: must NOT itself be a Thread and must expose create_thread.
        if isinstance(channel, discord.Thread) or not hasattr(channel, "create_thread"):
            logger.info(
                "EmbedLogger: admin channel cannot host threads; "
                "per-category threads disabled, using main channel."
            )
            return

        # Load persisted thread ids so existing threads are reused after a
        # restart. Startup logs can fire before this runs, so _get_thread_for
        # also lazy-loads via _ensure_persisted_loaded().
        await self._ensure_persisted_loaded()

    async def _ensure_persisted_loaded(self) -> None:
        """Load persisted thread ids from the DB exactly once (idempotent).

        Critical: the startup status embeds are emitted from init_core_services
        BEFORE EmbedLogger.setup()/_ensure_threads() runs. Without lazy-loading
        here, _persisted_thread_ids would be empty for those early logs and the
        bot would create duplicate threads instead of reusing the persisted ones.
        """
        if getattr(self, "_persisted_loaded", False):
            return
        # Serialize the load: concurrent early logs would otherwise all enter
        # the DB load path at once. Lock is created lazily (test-friendly).
        lock = getattr(self, "_persisted_load_lock", None)
        if lock is None:
            lock = self._persisted_load_lock = asyncio.Lock()
        async with lock:
            # Re-check after acquiring the lock (another coroutine may have won).
            if getattr(self, "_persisted_loaded", False):
                return
            pool = self._get_pool()
            if pool is None:
                return  # DB not ready yet — retry on the next call
            try:
                from bot.database.queries.log_threads_queries import LogThreadsQueries

                await LogThreadsQueries.ensure_schema(pool)
                stored = await LogThreadsQueries.get_all(pool)
                self._persisted_thread_ids = {
                    cat: int(info["thread_id"]) for cat, info in stored.items()
                }
                self._persisted_loaded = True
                logger.info(
                    "EmbedLogger: loaded %d persisted log thread id(s) for reuse.",
                    len(self._persisted_thread_ids),
                )
            except Exception as e:
                logger.warning(f"EmbedLogger: could not load persisted log threads: {e}")

    @staticmethod
    def _thread_name(category: LogCategory) -> str:
        """Stable, human-readable thread name for a category."""
        return f"📁 {category.value}"

    async def _persist_thread(self, category: LogCategory, thread_id: int) -> None:
        """Persist a category's thread id (graceful; no-op without a pool)."""
        pool = self._get_pool()
        if pool is None:
            return
        try:
            from bot.database.queries.log_threads_queries import LogThreadsQueries

            # Ensure the table exists. setup() may have run before the DB pool
            # was ready (pool was None -> ensure_schema no-op), so create it now
            # that we actually have a pool. CREATE TABLE IF NOT EXISTS is cheap.
            if not getattr(self, "_log_threads_schema_ready", False):
                await LogThreadsQueries.ensure_schema(pool)
                self._log_threads_schema_ready = True
            await LogThreadsQueries.upsert(
                pool,
                category=category.name,
                thread_id=int(thread_id),
                channel_id=int(self.admin_channel_id),
            )
        except Exception as e:
            logger.warning(f"EmbedLogger: failed to persist thread id for {category.name}: {e}")

    async def _forget_persisted_thread(self, category: LogCategory) -> None:
        """Drop a stale persisted thread id (e.g. the thread was deleted)."""
        self._persisted_thread_ids.pop(category.name, None)
        pool = self._get_pool()
        if pool is None:
            return
        try:
            from bot.database.queries.log_threads_queries import LogThreadsQueries

            await LogThreadsQueries.delete(pool, category.name)
        except Exception as e:
            logger.debug(f"EmbedLogger: failed to delete persisted thread: {e}")

    async def _resolve_persisted_thread(self, category: LogCategory) -> discord.Thread | None:
        """
        Try to resolve a previously persisted thread id into a live Thread.
        Returns the thread on success, ``None`` if there is no persisted id or
        the thread no longer exists (in which case the stale id is forgotten).
        """
        thread_id = self._persisted_thread_ids.get(category.name)
        if not thread_id:
            return None

        th = self.bot.get_channel(thread_id) if hasattr(self.bot, "get_channel") else None
        if th is None and hasattr(self.bot, "fetch_channel"):
            try:
                th = await self.bot.fetch_channel(thread_id)
            except Exception:
                th = None

        # Accept real discord.Thread objects, or anything send-capable that is
        # not the admin channel (duck-typed for tests / forward-compat).
        if isinstance(th, discord.Thread) or (
            th is not None and th is not self.admin_channel and hasattr(th, "send")
        ):
            return th

        # Persisted id no longer resolves to a thread -> forget it so we create
        # a fresh one exactly once.
        await self._forget_persisted_thread(category)
        return None

    async def _create_thread(
        self, channel: discord.TextChannel, name: str
    ) -> discord.Thread | None:
        """
        Create a public thread. Returns ``None`` on failure (graceful), and
        logs the failure at WARNING with the error type so it is visible in the
        logs whether the cause was a missing permission (``Forbidden``) or a
        rate-limit (HTTP 429).
        """
        try:
            return await channel.create_thread(
                name=name,
                type=discord.ChannelType.public_thread,
                auto_archive_duration=10080,  # 7 days
            )
        except discord.Forbidden as e:
            if not self._forbidden_warned:
                self._forbidden_warned = True
                logger.warning(
                    "EmbedLogger: bot lacks 'Create Public Threads' in the #logs "
                    "channel — logs stay in the main channel. Grant the bot "
                    "'Create Public Threads' + 'Send Messages in Threads'. (%s)",
                    e,
                )
            else:
                logger.warning(f"EmbedLogger: Forbidden creating thread '{name}': {e}")
            return None
        except discord.HTTPException as e:
            status = getattr(e, "status", None)
            if status == 429:
                logger.warning(
                    f"EmbedLogger: rate limited (429) creating thread '{name}'; "
                    f"will retry lazily on next log. ({e})"
                )
            else:
                logger.warning(f"EmbedLogger: HTTP error creating thread '{name}': {e}")
            return None
        except Exception as e:
            logger.warning(
                f"EmbedLogger: failed to create thread '{name}' " f"({type(e).__name__}): {e}"
            )
            return None

    async def _find_thread_by_name(self, channel, name: str):
        """
        Find an existing thread (active OR archived) under ``channel`` whose name
        equals ``name``.

        This lets the logger re-bind to threads created by a *previous* run when
        the persisted id store was lost/cleared (e.g. DB reset, fresh deploy with
        an empty table). Without this, a missing persisted id makes the bot create
        a brand-new thread and silently abandon the old one the user is still
        watching — exactly the "threads exist but stopped logging" symptom.

        Best-effort / graceful: any API error falls through to ``None`` so the
        caller creates a fresh thread instead.
        """
        cid = getattr(channel, "id", None)
        bot_user_id = getattr(getattr(self.bot, "user", None), "id", None)

        def _pick(matches):
            """Prefer the bot's own thread when several share the same name
            (avoids binding to a manually-created look-alike thread)."""
            if not matches:
                return None
            if bot_user_id is not None:
                for th in matches:
                    if getattr(th, "owner_id", None) == bot_user_id:
                        return th
            return matches[0]

        # 1) Active threads via the guild API. The gateway cache (channel.threads)
        #    is empty before READY and may be incomplete after — which previously
        #    caused duplicate-thread creation. The API call is authoritative.
        try:
            guild = getattr(channel, "guild", None)
            if guild is not None and hasattr(guild, "active_threads"):
                matches = [
                    th
                    for th in await guild.active_threads()
                    if getattr(th, "parent_id", None) == cid and getattr(th, "name", None) == name
                ]
                found = _pick(matches)
                if found is not None:
                    return found
        except Exception as e:
            logger.debug(f"EmbedLogger: active_threads() scan failed: {e}")
        # 2) Gateway cache (cheap fallback).
        try:
            matches = [
                th
                for th in (getattr(channel, "threads", None) or [])
                if getattr(th, "name", None) == name
            ]
            found = _pick(matches)
            if found is not None:
                return found
        except Exception as e:
            logger.debug(f"EmbedLogger: active-thread cache scan failed: {e}")
        # 3) Archived public threads (paginated async iterator in discord.py).
        #    Bounded scan — modestly above the old 100 so the bot's own archived
        #    thread is found even on busier channels.
        try:
            matches = []
            async for th in channel.archived_threads(limit=200):
                if getattr(th, "name", None) == name:
                    matches.append(th)
            found = _pick(matches)
            if found is not None:
                return found
        except Exception as e:
            logger.debug(f"EmbedLogger: archived-thread scan failed: {e}")
        return None

    async def _reactivate_thread(self, thread):
        """Make a reused thread usable again: unarchive it if needed.

        Returns the live thread, or ``None`` if it can't be reactivated (locked,
        or missing Manage Threads) so the caller creates a fresh one instead of
        looping forever on a dead thread — sending to an archived thread raises
        and would otherwise fall back to the main channel on every single log.
        """
        if not getattr(thread, "archived", False):
            return thread
        if getattr(thread, "locked", False):
            logger.debug("EmbedLogger: reused thread is locked; will create a new one.")
            return None
        try:
            # Re-apply the 7-day auto-archive (same as _create_thread): plain
            # unarchiving would reset the timer to the guild default (often
            # 60 min) and the thread would re-archive after an hour of silence.
            return await thread.edit(archived=False, auto_archive_duration=10080)
        except Exception as e:
            logger.debug(f"EmbedLogger: could not unarchive reused thread: {e}")
            return None

    async def _get_thread_for(self, category: LogCategory) -> discord.Thread | None:
        """
        Lazily resolve the thread for ``category``: return the cached thread if
        present, otherwise reuse a persisted thread (by id), otherwise re-bind to
        an existing thread with the same name, otherwise create a new one (once)
        and persist its id.

        Returns ``None`` (so the caller falls back to the main channel) when
        threads are disabled, the admin channel cannot host threads, or creation
        fails (permissions/rate-limit). Never raises into the caller.
        """
        if not self.use_threads:
            return None

        cached = self._threads.get(category)
        if cached is not None:
            return cached

        channel = self.admin_channel
        if (
            channel is None
            or isinstance(channel, discord.Thread)
            or not hasattr(channel, "create_thread")
        ):
            return None

        # Serialize per-category creation so concurrent logs don't double-create.
        lock = self._thread_locks.setdefault(category, asyncio.Lock())
        async with lock:
            # Re-check after acquiring the lock (another coroutine may have won).
            cached = self._threads.get(category)
            if cached is not None:
                return cached

            # Logs can fire before setup() ran _ensure_threads, so make sure the
            # persisted ids are loaded before we try to reuse by id.
            await self._ensure_persisted_loaded()

            # 1) Reuse a thread we already know: persisted id first (survives
            #    restarts, no 429), then re-bind by NAME via the guild API
            #    (recovers threads after a lost/empty persistence store instead
            #    of spawning duplicates and abandoning the user's threads).
            th = await self._resolve_persisted_thread(category)
            if th is None:
                th = await self._find_thread_by_name(channel, self._thread_name(category))

            # 2) Make sure the reused thread is usable (unarchive if needed). If
            #    it can't be revived (locked / no perms), drop it and create one.
            if th is not None:
                th = await self._reactivate_thread(th)
            if th is not None:
                await self._persist_thread(category, th.id)

            # 3) Otherwise create a fresh one (lazily, one category at a time).
            if th is None:
                th = await self._create_thread(channel, self._thread_name(category))
                if th is not None:
                    logger.info(
                        "EmbedLogger: created NEW thread for %s (no persisted/by-name "
                        "match): %s",
                        category.name,
                        th.id,
                    )
                    await self._persist_thread(category, th.id)

            if th is not None:
                self._threads[category] = th
            return th

    def _target_for(self, category: LogCategory):
        """
        Synchronous send-target lookup: the cached thread if one has already been
        resolved/created, otherwise the main admin channel (graceful fallback).

        NOTE: lazy creation happens in the async send path via
        :meth:`_target_for_async` before this is used. This sync variant is kept
        for backwards compatibility and never triggers thread creation.
        """
        th = self._threads.get(category)
        if th is not None:
            return th
        return self.admin_channel

    async def _target_for_async(self, category: LogCategory):
        """
        Async send-target lookup that triggers lazy thread creation on first use.
        Falls back to the main admin channel if no thread is/are available.
        """
        th = await self._get_thread_for(category)
        if th is not None:
            return th
        return self.admin_channel

    async def _safe_send_to(self, target, embed: Embed) -> discord.Message | None:
        """
        Send an embed to a specific target (thread or channel) with graceful
        error handling. Falls back to the main admin channel if a thread was
        deleted/archived. Never raises into the caller.
        """
        if target is None:
            target = self.admin_channel
        if target is None:
            return None

        try:
            message = await target.send(embed=embed)
            self.stats["logs_sent"] += 1
            return message
        except discord.HTTPException as e:
            # Thread might be archived/deleted (10003/10008) -> retry on main.
            if target is not self.admin_channel and self.admin_channel is not None:
                # Drop the dead thread from cache (and forget its persisted id)
                # so we don't keep retrying it; a fresh one is created lazily
                # on the next log of that category. Compare by thread id, not
                # object identity — references may differ (fetch vs cache) and
                # an unevicted dead thread would fail every future log.
                target_id = getattr(target, "id", None)
                for cat, th in list(self._threads.items()):
                    if th is target or (
                        target_id is not None and getattr(th, "id", None) == target_id
                    ):
                        self._threads.pop(cat, None)
                        await self._forget_persisted_thread(cat)
                try:
                    # Rate-limit/dedup the root fallback too — a dead thread
                    # must not turn every log into an uncontrolled burst on the
                    # root channel (Discord 429 source).
                    fallback_hash = hashlib.sha256(
                        repr((embed.title, embed.description)).encode("utf-8")
                    ).hexdigest()[:16]
                    if self._should_rate_limit(f"fallback:{fallback_hash}"):
                        logger.debug("EmbedLogger: rate limited fallback to root channel")
                        self.stats["logs_failed"] += 1
                        return None
                    message = await self.admin_channel.send(embed=embed)
                    self.stats["logs_sent"] += 1
                    return message
                except Exception as e2:
                    logger.debug(f"EmbedLogger fallback send failed: {e2}")
            else:
                if getattr(e, "status", None) == 429:
                    logger.warning("Discord rate limited admin logging")
                else:
                    logger.debug(f"Failed to send admin embed: {e}")
            self.stats["logs_failed"] += 1
        except Exception as e:
            logger.debug(f"Failed to send admin embed to target: {e}")
            self.stats["logs_failed"] += 1
        return None

    async def _route(
        self,
        category: LogCategory,
        embed: Embed,
        *,
        dedup_title: str = "",
        dedup_fields: list[tuple] | dict[str, Any] | None = None,
        dedup_key: str | None = None,
        dedup: bool = True,
        level: LogLevel = LogLevel.INFO,
        vzdy: bool = False,
    ) -> discord.Message | None:
        """
        Single routing path shared by EVERY specialised ``log_*`` method: post
        ``embed`` into ``category``'s thread (lazy create / reuse-by-id /
        reuse-by-name / persist) with optional TTL dedup, falling back to the
        main admin channel only when no thread is available.

        Before v2 consolidation, the specialised methods (auth, moderation,
        security, command, performance, database, service) used the legacy
        :meth:`_safe_send` which always targeted the MAIN channel — so their
        events never reached the per-category threads. Routing them through here
        fixes "logging into the threads stopped working".

        The gate is here, not at the callers
        ------------------------------------
        Until 2026-08-04 ``discord_log_policy`` was applied in only two of eighteen
        entry points. The others called ``_route`` or ``_safe_send_to`` directly
        and bypassed the ``DISCORD_LOG_PROFILE`` setting. The worst case was
        ``ServerLogCog``, which reaches into this private method from outside and
        sent 784 messages a day in a category the profile is meant to drop.

        So the check sits here - in the single place every send passes through.
        Anyone who wants to bypass it has to write ``vzdy=True``, which is visible
        when reading the code and in the diff. Today that applies to errors (they
        always go out) and to panels that are rewritten in place.
        """
        if not vzdy and not self._allowed_in_discord(
            category, level, embed.title or dedup_title or "", embed.description or ""
        ):
            return None
        if dedup:
            key = compute_dedup_key(category, dedup_title, dedup_fields, dedup_key)
            if self._dedup.is_duplicate(key):
                logger.debug(f"EmbedLogger: deduped routed event {key}")
                return None
        if not self.admin_channel:
            self.admin_channel = await self._resolve_channel()
            if self.admin_channel:
                self._setup_done = True
        return await self._safe_send_to(await self._target_for_async(category), embed)

    async def log_event(
        self,
        category: LogCategory,
        title: str,
        description: str,
        level: LogLevel = LogLevel.INFO,
        fields: list[tuple] | dict[str, Any] | None = None,
        dedup_key: str | None = None,
    ) -> discord.Message | None:
        """
        v2 primary entrypoint: post an embed into the thread for ``category``
        (graceful fallback to the main channel), with TTL deduplication.

        Delegates to :meth:`_route` so dedup + channel resolution + thread
        routing stay consistent with every other ``log_*`` method.

        Returns the sent message, or None if it was deduped/dropped.
        """
        # The gate is deliberately not here - `_route` does it, so there is only
        # one and it cannot be bypassed. See the comment at `_route`.
        embed = self._create_base_embed(title, description, level)
        self._add_fields_to_embed(embed, fields)
        embed.set_footer(text=f"{category.value} • Category Log")

        return await self._route(
            category,
            embed,
            dedup_title=title,
            dedup_fields=fields,
            dedup_key=dedup_key,
            level=level,
        )

    async def update_status(
        self,
        key: str,
        category: LogCategory,
        title: str,
        description: str,
        level: LogLevel = LogLevel.INFO,
        fields: list[tuple] | dict[str, Any] | None = None,
    ) -> discord.Message | None:
        """
        Maintain a SINGLE self-updating message per ``key``. If a message for
        the key already exists it is edited in place; otherwise a new one is
        posted. If the tracked message was deleted, it is transparently
        re-posted. Never raises into the caller.
        """
        if not self.admin_channel:
            self.admin_channel = await self._resolve_channel()
            if self.admin_channel:
                self._setup_done = True

        embed = self._create_base_embed(title, description, level)
        self._add_fields_to_embed(embed, fields)
        embed.set_footer(text=f"{category.value} • Live Status")

        target = await self._target_for_async(category)
        tracked = self._status_messages.get(key)

        if tracked is not None:
            tracked_target, message_id = tracked
            try:
                msg = await tracked_target.fetch_message(message_id)
                await msg.edit(embed=embed)
                return msg
            except Exception as e:
                # Message deleted / not found -> drop and re-post below.
                logger.debug(f"EmbedLogger: status '{key}' edit failed, re-post: {e}")
                self._status_messages.pop(key, None)

        msg = await self._safe_send_to(target, embed)
        if msg is not None:
            # Remember the *actual* channel the message landed in (handles
            # thread->main fallback) so future edits target the right place.
            self._status_messages[key] = (msg.channel, msg.id)
        return msg

    def bump(self, category: LogCategory, metric: str, n: int = 1) -> int:
        """Increment an in-memory aggregation counter. Returns new value."""
        return self._counters.bump(category, metric, n)

    async def flush_summary(
        self,
        category: LogCategory,
        key: str,
        title: str,
        description: str | None = None,
    ) -> discord.Message | None:
        """
        Post/update (via :meth:`update_status`) a summary embed of the
        accumulated counters for ``category`` and reset them to zero.

        If there is nothing to report, this is a no-op (returns None).
        """
        if self._counters.is_empty(category):
            return None

        counts = self._counters.reset(category)
        fields = [(metric, str(value), True) for metric, value in sorted(counts.items())]
        return await self.update_status(
            key=key,
            category=category,
            title=title,
            description=description or "Aggregated activity summary",
            level=LogLevel.INFO,
            fields=fields,
        )

    def register_flush_job(self, category: LogCategory, key: str, title: str) -> None:
        """
        Register a (category, key, title) job to be flushed by the periodic
        loop. Safe to call before or after setup.
        """
        job = (category, key, title)
        if job not in self._flush_jobs:
            self._flush_jobs.append(job)

    def _start_flush_loop(self) -> None:
        """Start the periodic aggregation flush loop (idempotent, graceful)."""
        if self._flush_task is not None and not self._flush_task.done():
            return
        if self._flush_interval <= 0:
            return
        try:
            self._flush_task = asyncio.create_task(self._flush_loop())
        except RuntimeError:
            # No running event loop (e.g. unit tests) -> skip silently.
            logger.debug("EmbedLogger: no event loop for flush task; skipping")

    async def _flush_loop(self) -> None:
        """Periodically flush all registered aggregation jobs.

        The loop sleeps one minute at a time and runs each job when it is due. It
        used to sleep the whole `flush_interval` (15 min), which would force the
        same period on the overview panel - the promised five minutes would
        silently become fifteen.
        """
        posledni_flush = 0.0
        posledni_panel = 0.0
        try:
            while True:
                await asyncio.sleep(60)
                ted = time.monotonic()

                if self._panel_prehled and (ted - posledni_panel) >= self._panel_interval:
                    posledni_panel = ted
                    try:
                        await self.obnov_prehled()
                    except Exception as e:
                        logger.debug("EmbedLogger: panel přehledu selhal: %s", e)
                    try:
                        await self.obnov_verejny_stav()
                    except Exception as e:
                        logger.debug("EmbedLogger: veřejný panel selhal: %s", e)

                if (ted - posledni_flush) < self._flush_interval:
                    continue
                posledni_flush = ted

                for category, key, title in list(self._flush_jobs):
                    try:
                        await self.flush_summary(category, key, title)
                    except Exception as e:
                        logger.debug(f"EmbedLogger: flush job {key} failed: {e}")
                # Prune incident fingerprints. `IncidentTracker.prune()` existed
                # exactly for this, but nobody called it - every unique error
                # fingerprint would stay in memory forever. A slow but real
                # memory leak in a process that runs for months.
                try:
                    dropped = self._incidents.prune()
                    if dropped:
                        logger.debug("EmbedLogger: uklizeno %d starých otisků incidentů", dropped)
                except Exception as e:
                    logger.debug(f"EmbedLogger: incident prune failed: {e}")

        except asyncio.CancelledError:
            # Final flush on shutdown (best effort).
            for category, key, title in list(self._flush_jobs):
                with contextlib.suppress(Exception):
                    await self.flush_summary(category, key, title)
            raise

    async def shutdown(self) -> None:
        """Cancel the flush loop gracefully (final flush happens on cancel)."""
        task = self._flush_task
        self._flush_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _create_base_embed(self, title: str, description: str, level: LogLevel) -> Embed:
        """Create base embed with consistent formatting"""
        color, emoji = level.value

        embed = Embed(
            title=f"{emoji} {title}",
            description=description[:2000] if description else None,  # Discord limit
            color=color,
            timestamp=datetime.utcnow(),
        )

        # Track statistics
        self.stats["logs_by_level"][level.name] += 1

        return embed

    def _add_fields_to_embed(self, embed: Embed, fields: list[tuple] | dict[str, Any] | None):
        """Add fields to embed with proper formatting"""
        if not fields:
            return

        if isinstance(fields, dict):
            # Convert dict to list of tuples
            field_list = [(k, v, len(str(v)) < 50) for k, v in fields.items()]
        else:
            field_list = fields

        for field in field_list:
            if len(field) == 2:
                name, value = field
                inline = len(str(value)) < 50  # Auto-determine inline
            elif len(field) == 3:
                name, value, inline = field
            else:
                continue

            # Ensure field values are strings and within Discord limits
            name = str(name)[:256]
            value = str(value)[:1024] if value else "N/A"

            try:
                embed.add_field(name=name, value=value, inline=bool(inline))

                # Discord has a limit of 25 fields per embed
                if len(embed.fields) >= 25:
                    break
            except Exception as e:
                logger.debug(f"Failed to add field {name}: {e}")

    # --------------- Authentication Logging Methods ---------------

    async def _finalize_pending_auth_embed(self, user_id: str, embed: Embed) -> None:
        """Resolve a pending auth embed (log_auth_start) to its final state.

        The pending message may live in the ROOT channel (posted before the
        AUTH thread existed) — editing it there would update the wrong place.
        When the current AUTH target differs from the message's channel, the
        old message is deleted (best effort) and the final embed is posted to
        the proper target instead. Never raises into the caller.
        """
        # Key is always a string. `log_auth_start` gets it as `user_id` from one
        # part of the auth flow and `log_auth_success` as `discord_user_id` from
        # another; if just one of them is an int the lookup misses - and instead
        # of rewriting the pending embed a second message is sent. From outside
        # it looks like "the logger is spamming", not like a type mismatch.
        message = self.pending_embeds.get(str(user_id))
        if message is None:
            # Restart between the start and end of verification - the link is in the DB.
            with contextlib.suppress(Exception):
                from bot.database.queries.log_panel_queries import LogPanelQueries

                ulozene = await LogPanelQueries.nacti(self._db_pool(), f"auth:{user_id}")
                if ulozene:
                    channel_id, message_id = ulozene
                    kanal = self.bot.get_channel(channel_id)
                    if kanal is not None:
                        message = await kanal.fetch_message(message_id)
        if not message:
            await self._route(LogCategory.AUTH, embed, dedup=False, level=LogLevel.AUTH)
            return
        try:
            target = await self._target_for_async(LogCategory.AUTH)
            msg_channel_id = getattr(getattr(message, "channel", None), "id", None)
            if target is not None and msg_channel_id != getattr(target, "id", None):
                # Pending embed landed elsewhere -> repost in the right place.
                with contextlib.suppress(Exception):
                    await message.delete()
                await self._safe_send_to(target, embed)
            else:
                await message.edit(embed=embed)
        except Exception:
            await self._route(LogCategory.AUTH, embed, dedup=False, level=LogLevel.AUTH)
        finally:
            self.pending_embeds.pop(str(user_id), None)
            with contextlib.suppress(Exception):
                from bot.database.queries.log_panel_queries import LogPanelQueries

                await LogPanelQueries.zapomen(self._db_pool(), f"auth:{user_id}")

    async def log_auth_start(self, user_id: str, username: str) -> int | None:
        """Log authentication start with pending status"""
        embed = self._create_base_embed(
            title="🔒 Authentication Started",
            description="User initiated VSB SSO authentication process",
            level=LogLevel.AUTH,
        )

        self._add_fields_to_embed(
            embed,
            {
                "Discord User": f"<@{user_id}>",
                "Username": username,
                "User ID": f"`{user_id}`",
                "Status": "⏳ Processing...",
                "Provider": "VSB SSO",
                "Time": datetime.utcnow().strftime("%H:%M:%S UTC"),
            },
        )

        embed.set_footer(text="VSB SSO Authentication • Step 1/3")
        embed.set_thumbnail(url="https://cdn.discordapp.com/embed/avatars/0.png")

        message = await self._route(
            LogCategory.AUTH,
            embed,
            dedup_title="Authentication Started",
            dedup_key=f"auth_start_{user_id}",
            dedup=False,
            level=LogLevel.AUTH,
        )
        if message:
            self.pending_embeds[str(user_id)] = message
            # Into the database too. Verification takes tens of seconds and a
            # deploy can land exactly between start and end - which is what
            # happened on 2026-08-04 (Started 22:38, restart 22:39, Successful
            # 22:39). A link kept only in memory is lost and a second message is
            # created instead of a rewrite; it looks like "the logger is spamming again".
            with contextlib.suppress(Exception):
                from bot.database.queries.log_panel_queries import LogPanelQueries

                await LogPanelQueries.zapamatuj(
                    self._db_pool(),
                    f"auth:{user_id}",
                    message.channel.id,
                    message.id,
                )
            return message.id
        return None

    async def log_auth_success(self, user_id: str, user_info: dict[str, Any]):
        """Log successful authentication with user details"""
        login = user_info.get("uid", "unknown")
        email = user_info.get("mail", "not provided")
        first_name = user_info.get("givenName", "")
        last_name = user_info.get("sn", "")
        groups = user_info.get("groups", [])
        affiliations = user_info.get("eduPersonAffiliation", [])

        is_teacher = any(
            "employee" in str(g).lower() or "staff" in str(g).lower() or "faculty" in str(g).lower()
            for g in (groups + affiliations)
        )
        role = "👨‍🏫 Teacher" if is_teacher else "🎓 Student"
        role_emoji = "👨‍🏫" if is_teacher else "🎓"

        embed = self._create_base_embed(
            title="✅ Authentication Successful",
            description="User successfully verified via VSB SSO and granted server access",
            level=LogLevel.SUCCESS,
        )

        self._add_fields_to_embed(
            embed,
            {
                "Discord User": f"<@{user_id}>",
                "VSB Login": f"`{login}`",
                "Role Assigned": f"{role_emoji} {role.split(' ')[1]}",
                "Full Name": (
                    f"{first_name} {last_name}" if first_name and last_name else "Not provided"
                ),
                "Email": f"`{email}`" if email != "not provided" else "Not provided",
                "Status": "✅ Verified & Active",
            },
        )

        if groups:
            groups_str = ", ".join(groups[:3])
            if len(groups) > 3:
                groups_str += f" (+{len(groups)-3} more)"
            embed.add_field(name="Groups", value=f"```{groups_str}```", inline=False)

        if affiliations:
            embed.add_field(name="Affiliations", value=", ".join(affiliations), inline=False)

        embed.set_footer(
            text=f"VSB SSO • Completed at {datetime.utcnow().strftime('%H:%M:%S UTC')}"
        )
        embed.set_thumbnail(url="https://cdn.discordapp.com/attachments/1/1/success.png")

        await self._finalize_pending_auth_embed(user_id, embed)

    async def log_auth_failure(self, user_id: str, reason: str, error_details: str | None = None):
        """Log authentication failure with detailed error information"""
        embed = self._create_base_embed(
            title="❌ Authentication Failed",
            description="VSB SSO authentication process failed",
            level=LogLevel.ERROR,
        )

        self._add_fields_to_embed(
            embed,
            {
                "Discord User": f"<@{user_id}>",
                "User ID": f"`{user_id}`",
                "Status": "❌ Failed",
                "Failure Reason": f"```{reason}```",
                "Time": datetime.utcnow().strftime("%H:%M:%S UTC"),
            },
        )

        if error_details:
            # Truncate error details to prevent embed overflow
            truncated_details = (
                error_details[:800] + "..." if len(error_details) > 800 else error_details
            )
            embed.add_field(
                name="Technical Details", value=f"```{truncated_details}```", inline=False
            )

        embed.add_field(
            name="Suggested Actions",
            value="• User should try authentication again\n• Check VSB SSO service status\n• Verify network connectivity",
            inline=False,
        )

        embed.set_footer(text=f"VSB SSO • Failed at {datetime.utcnow().strftime('%H:%M:%S UTC')}")

        await self._finalize_pending_auth_embed(user_id, embed)

    # --------------- System & Service Logging Methods ---------------

    async def log_system_event(
        self,
        title: str,
        description: str,
        level: LogLevel = LogLevel.INFO,
        fields: list[tuple] | dict[str, Any] | None = None,
    ):
        """Log system events with detailed information (routed to SYSTEM thread)."""
        await self.log_event(
            category=LogCategory.SYSTEM,
            title=title,
            description=description,
            level=level,
            fields=fields,
        )

    async def log_service_event(
        self,
        service_name: str,
        event_type: str,
        description: str,
        level: LogLevel = LogLevel.INFO,
        details: dict[str, Any] | None = None,
    ):
        """Log service-specific events"""
        embed = self._create_base_embed(
            title=f"[{service_name}] {event_type}", description=description, level=level
        )

        if details:
            self._add_fields_to_embed(embed, details)

        embed.set_footer(text=f"{service_name} Service Monitor")

        # Track service-specific statistics
        if service_name not in self.stats["logs_by_service"]:
            self.stats["logs_by_service"][service_name] = 0
        self.stats["logs_by_service"][service_name] += 1

        await self._route(
            infer_category(service_name),
            embed,
            dedup_title=f"[{service_name}] {event_type}",
            dedup_key=f"service_{service_name}_{event_type}".lower().replace(" ", "_"),
            level=level,
        )

    async def log_database_operation(
        self, operation: str, table: str, affected_rows: int = 0, details: str | None = None
    ):
        """Log database operations with performance metrics"""
        embed = self._create_base_embed(
            title="🗄️ Database Operation",
            description=f"Database operation executed: **{operation}**",
            level=LogLevel.DATABASE if hasattr(LogLevel, "DATABASE") else LogLevel.INFO,
        )

        self._add_fields_to_embed(
            embed,
            {
                "Operation": operation,
                "Table": f"`{table}`",
                "Affected Rows": str(affected_rows),
                "Timestamp": datetime.utcnow().strftime("%H:%M:%S UTC"),
            },
        )

        if details:
            # Safely truncate SQL details. Guard against an empty password
            # needle — str.replace("", x) splices x between every character and
            # would corrupt the SQL rather than redact it.
            safe_details = details
            pw = getattr(getattr(self.bot, "config", None), "db_password", "") or ""
            if pw:
                safe_details = safe_details.replace(pw, "[REDACTED]")
            truncated_details = (
                safe_details[:500] + "..." if len(safe_details) > 500 else safe_details
            )
            embed.add_field(
                name="Query Details", value=f"```sql\n{truncated_details}\n```", inline=False
            )

        embed.set_footer(text="Database Monitor")
        await self._route(
            LogCategory.DATABASE,
            embed,
            dedup_title="Database Operation",
            dedup_key=f"db_{operation}_{table}".lower(),
            level=LogLevel.DATABASE if hasattr(LogLevel, "DATABASE") else LogLevel.INFO,
        )

    async def log_error(self, service: str, error: Exception, context: str | None = None):
        """Log errors with full context and debugging information"""
        embed = self._create_base_embed(
            title="🚨 Service Error",
            description=f"Error occurred in **{service}**",
            level=LogLevel.CRITICAL,
        )

        error_type = type(error).__name__
        error_msg = str(error)[:1000]  # Limit error message length

        # Fingerprint instead of `hash()`: the built-in hash is randomized per
        # process (PYTHONHASHSEED), so the old "Error ID" differed after every
        # restart and nothing could be traced by it. This ID is stable and is
        # also the incident key in `bot_incidents`.
        fp = incident_fingerprint(service, error_type, str(error))
        alerted = self._incidents.record(fp)

        self._add_fields_to_embed(
            embed,
            {
                "Service": service,
                "Error Type": f"`{error_type}`",
                "Timestamp": datetime.utcnow().strftime("%H:%M:%S UTC"),
                "Error ID": f"`{fp}`",
            },
        )

        await self._persist_incident(
            fp,
            service=service,
            error_type=error_type,
            message=str(error),
            context=context,
            alerted=alerted,
        )
        if alerted:
            await self._raise_incident(fp, service, error_type, error_msg)

        embed.add_field(name="Error Message", value=f"```python\n{error_msg}\n```", inline=False)

        if context:
            embed.add_field(name="Context", value=context[:500], inline=False)

        # Add traceback for debugging (truncated)
        tb = traceback.format_exc()
        if tb and tb != "NoneType: None\n":
            tb_short = tb[-800:]  # Last 800 chars of traceback
            embed.add_field(
                name="Traceback (tail)", value=f"```python\n{tb_short}\n```", inline=False
            )

        embed.add_field(
            name="Actions Taken",
            value="• Error logged for review\n• Service continues operation\n• Check logs for full details",
            inline=False,
        )

        embed.set_footer(text="Error Monitor • Automatic incident tracking")

        # v2: route to the ERROR thread with dedup (service+error type).
        dedup_key = f"error_{service}_{error_type}".lower()
        key = compute_dedup_key(LogCategory.ERROR, "Service Error", None, dedup_key)
        if self._dedup.is_duplicate(key):
            logger.debug(f"EmbedLogger: deduped error {key}")
            return

        if not self.admin_channel:
            self.admin_channel = await self._resolve_channel()
            if self.admin_channel:
                self._setup_done = True

        await self._safe_send_to(await self._target_for_async(LogCategory.ERROR), embed)

    # --------------- Moderation & Security Logging ---------------

    async def log_moderation_action(
        self,
        moderator_id: str,
        action: str,
        target_id: str,
        reason: str | None = None,
        additional_info: dict[str, Any] | None = None,
    ):
        """Log moderation actions with full audit trail"""
        embed = self._create_base_embed(
            title="⚖️ Moderation Action",
            description=f"Moderation action executed: **{action}**",
            level=LogLevel.WARNING,
        )

        self._add_fields_to_embed(
            embed,
            {
                "Moderator": f"<@{moderator_id}>",
                "Target": f"<@{target_id}>",
                "Action": action,
                "Timestamp": datetime.utcnow().strftime("%H:%M:%S UTC"),
            },
        )

        if reason:
            embed.add_field(name="Reason", value=reason[:500], inline=False)

        if additional_info:
            self._add_fields_to_embed(embed, additional_info)

        embed.set_footer(text="Moderation Monitor • Audit Trail")
        await self._route(
            LogCategory.MODERATION,
            embed,
            dedup_title="Moderation Action",
            dedup_key=f"moderation_{action}_{target_id}".lower().replace(" ", "_"),
            level=LogLevel.WARNING,
        )

    async def log_security_event(
        self,
        event_type: str,
        description: str,
        severity: str = "medium",
        user_id: str | None = None,
        details: dict[str, Any] | None = None,
    ):
        """Log security-related events"""
        level_map = {
            "low": LogLevel.INFO,
            "medium": LogLevel.WARNING,
            "high": LogLevel.ERROR,
            "critical": LogLevel.CRITICAL,
        }

        level = level_map.get(severity.lower(), LogLevel.WARNING)

        embed = self._create_base_embed(
            title=f"🛡️ Security Event - {event_type}", description=description, level=level
        )

        base_fields = {
            "Event Type": event_type,
            "Severity": severity.title(),
            "Timestamp": datetime.utcnow().strftime("%H:%M:%S UTC"),
        }

        if user_id:
            base_fields["User Involved"] = f"<@{user_id}>"

        self._add_fields_to_embed(embed, base_fields)

        if details:
            self._add_fields_to_embed(embed, details)

        embed.set_footer(text="Security Monitor • Real-time threat detection")
        await self._route(
            LogCategory.SECURITY,
            embed,
            dedup_title=f"Security Event - {event_type}",
            dedup_key=f"security_{event_type}_{severity}".lower().replace(" ", "_"),
            level=level,
        )

    # --------------- Performance & Monitoring ---------------

    async def log_performance_metric(
        self,
        operation: str,
        duration: float,
        success: bool = True,
        additional_metrics: dict[str, Any] | None = None,
    ):
        """Log performance metrics for monitoring"""
        level = LogLevel.SUCCESS if success else LogLevel.WARNING

        embed = self._create_base_embed(
            title="⚡ Performance Metric",
            description=f"Operation performance recorded: **{operation}**",
            level=level,
        )

        status = "✅ Success" if success else "⚠️ Issues detected"

        self._add_fields_to_embed(
            embed,
            {
                "Operation": operation,
                "Duration": f"{duration:.3f}s",
                "Status": status,
                "Timestamp": datetime.utcnow().strftime("%H:%M:%S UTC"),
            },
        )

        if additional_metrics:
            self._add_fields_to_embed(embed, additional_metrics)

        embed.set_footer(text="Performance Monitor • Real-time metrics")
        await self._route(
            LogCategory.SYSTEM,
            embed,
            dedup_title="Performance Metric",
            dedup_key=f"perf_{operation}".lower().replace(" ", "_"),
            level=level,
        )

    # --------------- Custom & Generic Logging ---------------

    async def log_custom(
        self,
        service: str,
        title: str,
        description: str,
        level: LogLevel = LogLevel.INFO,
        fields: list[tuple] | dict[str, Any] | None = None,
        footer: str | None = None,
        jen_web: bool = False,
    ):
        """
        Log custom events with flexible formatting.

        v2: the ``service`` string is mapped to a :class:`LogCategory` and the
        event is routed through :meth:`log_event` (per-category thread + TTL
        dedup). Behaviour ("something gets logged") and the signature are kept
        backwards compatible.

        ``jen_web=True`` is for **debug traces**: records that make sense when
        investigating "why did this person fail to verify", but do not belong in
        a channel for humans. Typically the intermediate steps of a CAS login -
        one login produces six of them and one embed summarizes the result anyway.
        The record is sent via `bot.log.web_only`, so it ends up in `bot_logs`
        and the web shows it; it just does not ping anyone.
        """
        # Track service statistics (unchanged behaviour).
        if service not in self.stats["logs_by_service"]:
            self.stats["logs_by_service"][service] = 0
        self.stats["logs_by_service"][service] += 1

        category = infer_category(service)

        if jen_web:
            _web_only_logger.info(
                "[%s] %s — %s%s",
                service,
                title,
                (description or "").replace("\n", " ")[:400],
                f" | {_normalize_fields(fields)}" if fields else "",
            )
            return

        embed = self._create_base_embed(
            title=f"[{service}] {title}", description=description, level=level
        )
        self._add_fields_to_embed(embed, fields)
        embed.set_footer(text=footer or f"{service} Service Monitor")

        # Via `_route`, not `_safe_send_to`: otherwise this path would bypass
        # the gate just like ServerLogCog used to.
        await self._route(
            category,
            embed,
            dedup_title=title,
            dedup_fields=fields,
            dedup_key=f"custom_{service}_{title}".lower().replace(" ", "_"),
            level=level,
        )

    # --------------- Convenience Methods ---------------

    async def log_command(
        self,
        actor_id: int,
        command: str,
        params: dict[str, Any] | None = None,
        *,
        succeeded: bool = True,
        error: Exception | None = None,
        scope: str | None = None,
        execution_time: float | None = None,
    ):
        """Log command execution with results and performance"""
        level = LogLevel.SUCCESS if succeeded else LogLevel.ERROR
        title = "Command Executed" if succeeded else "Command Failed"

        embed = self._create_base_embed(
            title=f"💻 {title}",
            description=f"<@{actor_id}> executed command **/{command}**",
            level=level,
        )

        fields = {
            "Command": f"/{command}",
            "User": f"<@{actor_id}>",
            "Result": "✅ Success" if succeeded else "❌ Failed",
            "Timestamp": datetime.utcnow().strftime("%H:%M:%S UTC"),
        }

        if scope:
            fields["Scope"] = scope

        if execution_time:
            fields["Execution Time"] = f"{execution_time:.3f}s"

        if params:
            param_str = ", ".join([f"{k}={v}" for k, v in params.items()])
            fields["Parameters"] = param_str[:500] + "..." if len(param_str) > 500 else param_str

        if error:
            fields["Error"] = str(error)[:300]

        self._add_fields_to_embed(embed, fields)
        embed.set_footer(text="Command Monitor • User action tracking")

        await self._route(
            LogCategory.COMMAND,
            embed,
            dedup_title=title,
            dedup_key=f"command_{command}_{actor_id}",
            level=level,
        )

    async def log_warning(
        self,
        title: str,
        description: str,
        fields: list[tuple] | dict[str, Any] | None = None,
    ):
        """Log warning events"""
        await self.log_custom(
            service="System",
            title=title,
            description=description,
            level=LogLevel.WARNING,
            fields=fields,
        )

    async def log_info(
        self,
        title: str,
        description: str,
        fields: list[tuple] | dict[str, Any] | None = None,
    ):
        """Log informational events"""
        await self.log_custom(
            service="System",
            title=title,
            description=description,
            level=LogLevel.INFO,
            fields=fields,
        )

    # --------------- Statistics & Health ---------------

    async def get_logging_stats(self) -> dict[str, Any]:
        """Get comprehensive logging statistics"""
        uptime = (datetime.utcnow() - self.stats["start_time"]).total_seconds()

        return {
            "uptime_seconds": uptime,
            "uptime_formatted": f"{uptime//3600:.0f}h {(uptime%3600)//60:.0f}m {uptime%60:.0f}s",
            "total_logs_sent": self.stats["logs_sent"],
            "total_logs_failed": self.stats["logs_failed"],
            "success_rate": round(
                (
                    self.stats["logs_sent"]
                    / max(1, self.stats["logs_sent"] + self.stats["logs_failed"])
                )
                * 100,
                2,
            ),
            "logs_by_level": dict(self.stats["logs_by_level"]),
            "logs_by_service": dict(self.stats["logs_by_service"]),
            "rate_limit_status": {
                "recent_messages": len(self.rate_limit["messages"]),
                "max_per_minute": self.rate_limit["max_per_minute"],
                "cached_messages": len(self.rate_limit["similar_message_cache"]),
            },
            "channel_status": {
                "channel_id": self.admin_channel_id,
                "setup_done": self._setup_done,
                "setup_attempted": self._setup_attempted,
                "channel_resolved": self.admin_channel is not None,
            },
        }

    async def log_stats_summary(self):
        """Log current logging system statistics"""
        stats = await self.get_logging_stats()

        await self.log_custom(
            service="Logging System",
            title="Statistics Summary",
            description="Current logging system performance and usage statistics",
            level=LogLevel.INFO,
            fields={
                "Uptime": stats["uptime_formatted"],
                "Logs Sent": f"{stats['total_logs_sent']} (Success: {stats['success_rate']}%)",
                "Failed Logs": str(stats["total_logs_failed"]),
                "Most Active Level": max(stats["logs_by_level"], key=stats["logs_by_level"].get),
                "Services Tracked": str(len(stats["logs_by_service"])),
                "Channel Status": (
                    "✅ Connected"
                    if stats["channel_status"]["channel_resolved"]
                    else "❌ Disconnected"
                ),
            },
        )

    async def health_check(self) -> bool:
        """Check logging system health"""
        try:
            if not self.admin_channel:
                return False

            # Try to send a test message (deleted immediately)
            test_embed = Embed(
                title="Health Check",
                description="Logging system health verification",
                color=Color.green(),
            )

            try:
                message = await self.admin_channel.send(embed=test_embed)
                await message.delete()
                return True
            except Exception:
                return False

        except Exception as e:
            logger.error(f"Logging health check failed: {e}")
            return False

    # ----------------------------------------------------------------- #
    # Persistent panels
    # ----------------------------------------------------------------- #

    async def panel(
        self, klic: str, embed: Embed, *, trvaly: bool = False, kanal_id: int | None = None
    ) -> discord.Message | None:
        """One message per key, rewritten in place. Never raises.

        ``trvaly=True`` stores the message ID in the database, so it is found
        even after a restart. Without it every deploy - and Watchtower does
        several a day - would leave another dead panel in the channel.

        ``trvaly=False`` keeps the ID only in memory, which is right for the run
        panel: it should be created anew after a restart, because it is a record
        of "this run started here".

        Panels bypass the gate (``vzdy=True``) on purpose. They are not events
        to react to - they are windows into state, and their value lies in
        always being there.
        """
        from bot.database.queries.log_panel_queries import LogPanelQueries

        pool = self._db_pool()

        # `kanal_id` is for panels outside the admin channel - the public status
        # goes to the info room that members read.
        if kanal_id:
            cil_kanal = self.bot.get_channel(kanal_id)
            if cil_kanal is None:
                with contextlib.suppress(Exception):
                    cil_kanal = await self.bot.fetch_channel(kanal_id)
        else:
            if not self.admin_channel:
                self.admin_channel = await self._resolve_channel()
            cil_kanal = self.admin_channel
        if cil_kanal is None:
            return None

        # 1) remembered in memory (fast path, also for non-persistent panels)
        ulozene = self._status_messages.get(klic)
        if ulozene is not None:
            cil, message_id = ulozene
            try:
                zprava = await cil.fetch_message(message_id)
                await zprava.edit(embed=embed)
                return zprava
            except Exception:
                self._status_messages.pop(klic, None)

        # 2) remembered in the database
        if trvaly and pool is not None:
            with contextlib.suppress(Exception):
                ulozene = await LogPanelQueries.nacti(pool, klic)
                if ulozene:
                    channel_id, message_id = ulozene
                    kanal = self.bot.get_channel(channel_id)
                    if kanal is not None:
                        try:
                            zprava = await kanal.fetch_message(message_id)
                            await zprava.edit(embed=embed)
                            self._status_messages[klic] = (kanal, zprava.id)
                            return zprava
                        except discord.NotFound:
                            # Someone deleted the panel - forget it and post a new one.
                            await LogPanelQueries.zapomen(pool, klic)

        # 3) new
        zprava = await self._safe_send_to(cil_kanal, embed)
        if zprava is None:
            return None
        self._status_messages[klic] = (zprava.channel, zprava.id)
        if trvaly and pool is not None:
            with contextlib.suppress(Exception):
                await LogPanelQueries.zapamatuj(pool, klic, zprava.channel.id, zprava.id)
        return zprava

    async def obnov_prehled(self) -> discord.Message | None:
        """Redraw the overview panel with current numbers."""
        from bot.database.queries.log_panel_queries import LogPanelQueries
        from bot.utils.log_panels import PANEL_PREHLED, postav_prehled

        data = await LogPanelQueries.cisla(self._db_pool())

        start = getattr(self.bot, "startup_time", None)
        if start is not None:
            with contextlib.suppress(Exception):
                data["uptime_s"] = (datetime.utcnow() - start).total_seconds()

        with contextlib.suppress(Exception):
            guild = next(iter(getattr(self.bot, "guilds", []) or []), None)
            if guild is not None:
                data["clenu"] = guild.member_count

        return await self.panel(PANEL_PREHLED, postav_prehled(data), trvaly=True)

    async def _stav_sluzeb(self) -> dict[str, bool]:
        """What is running and what is not. Never raises.

        It checks what a member can actually notice: that the bot responds, that
        verification works, that the web is alive and that AI responds. The
        database is deliberately not listed separately - it means nothing to a
        member and shows up the same way as a verification outage.
        """
        stav = {"bot": True}

        # Verification depends on the database and the web server with the callback.
        pool = self._db_pool()
        web = getattr(self.bot, "web_server", None)
        stav["overovani"] = pool is not None and web is not None
        if pool is not None:
            try:
                async with pool.acquire() as conn:
                    await conn.fetchval("SELECT 1")
            except Exception:
                stav["overovani"] = False

        # Web: one request to the home page. Short timeout - the panel is drawn
        # every few minutes and waiting ten seconds for a dead web is pointless.
        try:
            import aiohttp

            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s,
                s.get("https://vsb-discord.cz/") as r,
            ):
                stav["web"] = r.status < 500
        except Exception:
            stav["web"] = False

        try:
            from bot.utils.ai_helper import get_ai_service

            stav["ai"] = get_ai_service() is not None
        except Exception:
            stav["ai"] = False

        return stav

    async def obnov_verejny_stav(self) -> discord.Message | None:
        """Redraw the public panel in the info room."""
        from bot.database.queries.log_panel_queries import LogPanelQueries
        from bot.utils.log_panels import PANEL_VEREJNY, postav_verejny_stav

        kanal_id = int(os.getenv("PUBLIC_STATUS_CHANNEL_ID", "754122278203031697") or 0)
        if not kanal_id:
            return None

        data: dict[str, Any] = {"sluzby": await self._stav_sluzeb()}

        start = getattr(self.bot, "startup_time", None)
        if start is not None:
            with contextlib.suppress(Exception):
                data["uptime_s"] = (datetime.utcnow() - start).total_seconds()

        with contextlib.suppress(Exception):
            data.update(await LogPanelQueries.verejna_cisla(self._db_pool()))

        with contextlib.suppress(Exception):
            guild = next(iter(getattr(self.bot, "guilds", []) or []), None)
            if guild is not None:
                data["clenu"] = guild.member_count
                # Voice presence can be determined even without the presence
                # intent - voice channel members are held by the voice state
                # cache, not by presence.
                data["ve_voice"] = sum(len(k.members) for k in guild.voice_channels)
                if guild.icon:
                    data["ikona"] = guild.icon.url

        return await self.panel(
            PANEL_VEREJNY, postav_verejny_stav(data), trvaly=True, kanal_id=kanal_id
        )
