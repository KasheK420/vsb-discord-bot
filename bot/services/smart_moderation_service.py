"""
bot/services/smart_moderation_service.py
Enterprise-grade AI-powered smart moderation service with comprehensive logging

FEATURES:
- Advanced regex-based bad word detection with multiple languages
- Anti-raid protection with burst detection
- Link filtering with domain whitelist/blacklist
- Attachment scanning and file type validation
- Unicode confusables and zalgo text detection
- Academic misconduct detection (university-focused)
- Personal data leak prevention
- Sophisticated escalation rules with severity mapping
- Review queues for manual moderation
- Action templates and automated responses
- Comprehensive logging and incident tracking
"""

import asyncio
import contextlib
import copy
import hashlib
import json
import logging
import re
import time
import urllib.parse
from collections import defaultdict, deque
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import discord

from ..database.queries.moderation_queue_queries import (
    ModerationQueueQueries,
    is_stale_pending,
    severity_from_score,
)
from ..database.queries.user_warning_state_queries import UserWarningStateQueries
from ..utils.ai_helper import ask_ai, moderate_message
from ..utils.background import spawn
from ..utils.config import Config
from .logging_service import LogLevel

logger = logging.getLogger(__name__)

# How often the bot looks for decisions (from Discord buttons or from the web)
# that still need to be carried out. Contract section 2: ~15 s.
QUEUE_LOOP_INTERVAL_S = 15.0
# Pending queue rows older than this are expired at startup (contract).
QUEUE_EXPIRY_HOURS = 48
# After a failed warning-state read we stop hammering a dead database for this
# long; the counters simply behave like they did before (memory only).
WARN_STATE_RETRY_COOLDOWN_S = 60.0


# --------------------------------------------------------------------------- #
# Pure, dependency-free helpers (unit-testable without Discord/DB).
# --------------------------------------------------------------------------- #

# Discord IPv4 detection (used to exclude IPs from phone matching).
_IPV4_RE = re.compile(
    r"\b(?:(?:2(?:5[0-5]|[0-4]\d)|1?\d?\d)\.){3}(?:2(?:5[0-5]|[0-4]\d)|1?\d?\d)\b"
)
# Discord mention forms: @everyone, @here, <@123>, <@!123>, <@&123>, <#123>
_DISCORD_MENTION_RE = re.compile(r"(@everyone|@here|<@[!&]?\d+>|<#\d+>)")
# Strict email: requires a real TLD and is not part of a mention/handle.
_EMAIL_RE = re.compile(r"(?<![\w@#<])[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z]{2,}(?![\w>])")
# Strict phone: optional country/area code, then 9 grouped digits with separators.
# Excludes bare run-on integers (indexes, versions) because separators/grouping
# are required and word boundaries prevent matching inside longer tokens.
_PHONE_RE = re.compile(
    r"(?<![\w.])(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{2,4}\)[\s.\-]?)?\d{3}[\s.\-]\d{3}[\s.\-]?\d{3}(?![\w.])"
)


# Discord hard limit for a single timeout (communication disabled) is 28 days.
MAX_TIMEOUT_SECONDS = 28 * 24 * 3600

_DURATION_TOKEN_RE = re.compile(r"(?i)\s*(\d+)\s*([smhdw])")
_DURATION_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


# Unicode blocks where emoji actually live. Diacritics (Latin-1 Supplement,
# Latin Extended-A/B) fall into none of them, and that is exactly the point.
_EMOJI_RANGES: tuple[tuple[int, int], ...] = (
    (0x1F300, 0x1FAFF),  # symbols and pictographs, emoticons, supplements
    (0x1F000, 0x1F0FF),  # mahjong, playing cards
    (0x2600, 0x27BF),  # miscellaneous symbols + dingbats
    (0x2B00, 0x2BFF),  # arrows and geometric shapes
    (0xFE0F, 0xFE0F),  # variation selector-16 (emoji presentation)
    (0x1F1E6, 0x1F1FF),  # regional indicators (flags)
)


_CUSTOM_EMOJI_RE = re.compile(r"<a?:\w+:\d+>")


def _count_emoji(content: str) -> int:
    """Number of emoji in the text. Pure function.

    Deliberately **not** `ord(c) > 127`: on a Czech server that counts every
    á, č, ř, š, ž as an emoji. See the comment at `emoji_spam` in
    `_analyze_message_content`.

    Custom Discord emoji (`<:jmeno:123>`) are counted separately: in the text
    they are ASCII characters, so no range would catch them.
    """
    count = sum(1 for ch in content for lo, hi in _EMOJI_RANGES if lo <= ord(ch) <= hi)
    return count + len(_CUSTOM_EMOJI_RE.findall(content))


def parse_duration(text: str | int | None) -> int | None:
    """
    Parse a human moderation duration into seconds.

    Accepts:
      - compound tokens: "10m", "1h30m", "2d", "1w", "45s", "90" (bare = seconds)
      - integers / numeric strings (treated as seconds)

    Returns the clamped number of seconds in the inclusive range
    [1, MAX_TIMEOUT_SECONDS], or None when the input cannot be parsed or is
    non-positive. This is a pure helper (no Discord/DB) so it is unit-testable.
    """
    if text is None:
        return None
    if isinstance(text, bool):  # guard: bool is an int subclass
        return None
    if isinstance(text, (int, float)):
        seconds = int(text)
    else:
        s = str(text).strip().lower()
        if not s:
            return None
        if s.isdigit():
            seconds = int(s)
        else:
            matches = _DURATION_TOKEN_RE.findall(s)
            if not matches:
                return None
            # Reject stray characters that are not part of a recognised token.
            consumed = "".join(f"{n}{u}" for n, u in matches)
            if consumed != re.sub(r"\s+", "", s):
                return None
            seconds = sum(int(n) * _DURATION_UNIT_SECONDS[u] for n, u in matches)

    if seconds <= 0:
        return None
    return min(seconds, MAX_TIMEOUT_SECONDS)


def format_duration(seconds: int) -> str:
    """Human-readable Czech-ish compact duration (e.g. '1h 10m', '45s')."""
    seconds = int(seconds)
    if seconds <= 0:
        return "0s"
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size:
            qty, seconds = divmod(seconds, size)
            parts.append(f"{qty}{unit}")
    return " ".join(parts)


def validate_mod_target(
    *,
    target_id: int,
    actor_id: int,
    bot_id: int,
    target_is_admin: bool = False,
    target_top_role: int | None = None,
    actor_top_role: int | None = None,
    bot_top_role: int | None = None,
    guild_owner_id: int | None = None,
    require_role_hierarchy: bool = True,
) -> str | None:
    """
    Pure validation of a manual moderation target. Returns a Czech error string
    when the action must be refused, or None when it is allowed.

    Order of checks (most important first):
      - cannot target yourself
      - cannot target the bot
      - cannot target the guild owner
      - cannot target an administrator (manual escalations stay human-to-human)
      - role hierarchy: actor must be strictly above target, and the bot must be
        strictly above target (so Discord will actually let the action through)

    Role positions are optional integers (Discord role.position); when not
    supplied the hierarchy checks for that party are skipped.
    """
    if target_id == actor_id:
        return "Nemůžeš provést tuto akci sám na sobě."
    if target_id == bot_id:
        return "Nemůžu provést tuto akci sám na sobě (bot)."
    if guild_owner_id is not None and target_id == guild_owner_id:
        return "Nelze cílit na majitele serveru."
    if target_is_admin:
        return "Cíl je administrátor – manuální akci musí provést člověk přímo."
    if require_role_hierarchy:
        if (
            actor_top_role is not None
            and target_top_role is not None
            and target_top_role >= actor_top_role
        ):
            return "Cíl má stejnou nebo vyšší roli než ty – akci nelze provést."
        if (
            bot_top_role is not None
            and target_top_role is not None
            and target_top_role >= bot_top_role
        ):
            return "Cíl má vyšší roli než bot – Discord akci nepovolí."
    return None


def normalize_violation(name: str) -> str:
    """Strip the conventional '_detected' suffix so violation names match config keys."""
    if not name:
        return name
    if name.endswith("_detected"):
        return name[: -len("_detected")]
    return name


def detect_pii(content: str) -> bool:
    """
    Return True only for a *real* email or phone number.

    Safe by construction:
    - Discord mentions (@everyone/@here/<@id>/<#id>) are stripped first.
    - Valid IPv4 addresses are removed before phone scanning.
    - Phone requires grouped digits with separators (not a bare integer index).
    """
    if not content:
        return False

    # Remove Discord mentions entirely — they must never count as PII.
    text = _DISCORD_MENTION_RE.sub(" ", content)

    if _EMAIL_RE.search(text):
        return True

    # Strip IPv4 addresses so they are not mistaken for phone numbers.
    phone_text = _IPV4_RE.sub(" ", text)
    return bool(_PHONE_RE.search(phone_text))


def normalize_spam_content(content: str) -> str:
    """
    Normalize message content for cross-channel duplicate detection.

    Collapses whitespace, casefolds, and strips surrounding punctuation so that
    cosmetically tweaked copies of the same blast ("Free nitro!!!" vs
    "free nitro") still collapse to the same key. Pure / unit-testable.
    """
    t = (content or "").casefold()
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"[^\w ]+", "", t)
    return t.strip()


def detect_cross_channel_spam(
    events: list[tuple[int, str, float]],
    *,
    content: str,
    now: float,
    window_seconds: float,
    channels_threshold: int,
    min_length: int = 0,
) -> bool:
    """
    Pure cross-channel spam detector.

    Given a history of recent ``(channel_id, normalized_content, ts)`` events for
    a single user (the current message is expected to already be appended), and
    the current message's raw ``content``, return True when the SAME normalized
    content appears in at least ``channels_threshold`` DISTINCT channels within
    ``window_seconds``.

    Very short messages (below ``min_length`` after normalization) are ignored to
    avoid flagging things like "ok"/"+1" spammed naturally across channels.
    """
    norm = normalize_spam_content(content)
    if len(norm) < min_length:
        return False
    if not norm:
        return False

    channels: set[int] = set()
    for channel_id, ev_content, ts in events:
        if now - ts > window_seconds:
            continue
        if ev_content == norm:
            channels.add(channel_id)
    return len(channels) >= channels_threshold


def __service__():
    return SmartModerationService()


class SmartModerationService:
    """Enterprise-grade smart moderation with comprehensive filtering"""

    def __init__(self):
        self.bot = None
        self.embed_logger = None
        self.config = {}
        self.user_warnings = {}
        self.user_message_history = defaultdict(deque)  # For spam detection
        self.user_join_times = deque()  # For anti-raid
        self.ai_calls_today = 0
        # Date the AI-call counter belongs to; checked lazily so the budget
        # resets automatically at midnight even though the process runs for
        # weeks (no background task needed).
        self._ai_calls_date = date.today()
        self.compiled_regex = {}  # Cache compiled regex patterns
        self.review_queue = []  # Manual review queue
        # Runtime dry-run override set via /dryrun. None = defer to config/env;
        # True/False forces shadow mode on/off for the running process only.
        self._dry_run_override: bool | None = None

        # --- DB contract with the web (docs/2026-07-28-db-kontrakt-web.md) --- #
        # Background task polling `moderation_queue` for decisions to execute.
        self._queue_task: asyncio.Task | None = None
        # Queue rows currently being executed (Discord button vs. 15 s loop).
        self._executing: set[int] = set()
        self._cleanup_task: asyncio.Task | None = None
        # Escalation counters restored from `user_warning_state`: the number of
        # warnings a user had BEFORE this process started. Added on top of the
        # in-memory list so a restart no longer resets everyone to zero.
        self._persisted_warn: dict[str, int] = {}
        self._persisted_warn_last_at: dict[str, datetime] = {}
        self._warn_state_loaded: set[str] = set()
        # monotonic() timestamp until which we do not retry reading the state
        # (set after a DB failure so a dead database costs one query, not one
        # per message).
        self._warn_state_retry_after: float = 0.0

        # Rate limiting tracking
        self.user_rate_limits = defaultdict(deque)
        self.user_reaction_limits = defaultdict(deque)
        # Cross-channel spam tracking: per-user deque of
        # (channel_id, normalized_content, timestamp). Used to detect the same
        # (or near-identical) message blasted across several channels at once.
        self.user_cross_channel = defaultdict(lambda: deque(maxlen=50))

        # Load configuration
        self._load_configuration()
        self._compile_regex_patterns()

    def _load_configuration(self):
        """Load comprehensive moderation configuration"""
        config_path = Path("bot/config/moderation.json")

        try:
            if config_path.exists():
                with open(config_path, encoding="utf-8") as f:
                    self.config = json.load(f)
                logger.info(f"Loaded moderation config v{self.config.get('version', 'unknown')}")
            else:
                self._create_basic_config(config_path)
                logger.warning("Using basic fallback configuration")

        except Exception as e:
            logger.error(f"Failed to load moderation config: {e}")
            self.config = {"enabled": False}  # Safe fallback

    def _matches_any_bad_word(self, text: str) -> bool:
        """Check compiled regexes AND normalized 'hard terms' (for short messages)."""
        if not text:
            return False

        # 1) regex categories
        for key, patterns in self.compiled_regex.items():
            if not key.startswith("bad_words_"):
                continue
            for rx in patterns:
                if rx.search(text):
                    return True

        # 2) normalized hard-term scan
        norm = self._normalize_for_slurs(text)
        hard = self.config.get("hard_terms", {}).get("hate_slurs", [])
        return any(term in norm for term in hard)

    def analyze_text(self, text: str) -> tuple[int, list[str]]:
        """
        Lightweight analyzer for plain text (no Discord message object).
        Returns (suspicion_score, violations).
        """
        text = text or ""
        suspicion_score = 0
        violations: list[str] = []
        weights = self.config.get("suspicion_weights", {})

        # bad words
        for category, patterns in self.compiled_regex.items():
            if not category.startswith("bad_words_"):
                continue
            for rx in patterns:
                if rx.search(text):
                    suspicion_score += weights.get("bad_word", 10)
                    violations.append(f"{category.replace('bad_words_','')}_detected")
                    break  # one hit per category is enough

        # optional: simple zalgo check
        zalgo = self.compiled_regex.get("format_zalgo_regex")
        if zalgo and len(zalgo.findall(text)) > self.config.get("limits", {}).get(
            "zalgo_threshold", 6
        ):
            suspicion_score += weights.get("zalgo_text", 3)
            violations.append("zalgo_text")

        return suspicion_score, violations

    def _compile_regex_patterns(self):
        """Pre-compile regex patterns for performance"""
        self.compiled_regex = {}

        # Compile bad word patterns
        bad_words = self.config.get("bad_words", {})
        for category, patterns in bad_words.items():
            self.compiled_regex[f"bad_words_{category}"] = []
            for pattern in patterns:
                try:
                    self.compiled_regex[f"bad_words_{category}"].append(
                        re.compile(pattern, re.IGNORECASE | re.MULTILINE)
                    )
                except re.error as e:
                    logger.warning(f"Invalid regex pattern in {category}: {pattern} - {e}")

        # Compile format detectors
        format_detectors = self.config.get("format_detectors", {})
        for name, pattern in format_detectors.items():
            if isinstance(pattern, str):
                try:
                    self.compiled_regex[f"format_{name}"] = re.compile(pattern, re.IGNORECASE)
                except re.error as e:
                    logger.warning(f"Invalid format detector {name}: {pattern} - {e}")

    def _create_basic_config(self, config_path: Path):
        """Create minimal working configuration"""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config = {
            "enabled": True,
            "daily_ai_limit": 500,
            "limits": {"min_message_length": 15, "max_message_length": 1000},
            "bad_words": {"toxic": ["spam"]},
            "suspicion_weights": {"bad_word": 10},
        }

        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(self.config, f, indent=2)

    async def setup(self, bot: discord.Client, embed_logger=None):
        self.bot = bot
        self.embed_logger = embed_logger

        # attach the event listeners explicitly
        self.bot.add_listener(self.on_message, "on_message")
        self.bot.add_listener(self.on_message_edit, "on_message_edit")
        self.bot.add_listener(self.on_member_join, "on_member_join")
        self.bot.add_listener(self.on_reaction_add, "on_reaction_add")

        # optional: precompute/load the config, write info to the standard log
        logger.info(
            "[Moderation] Initialized: enabled=%s, hard_terms=%d, categories=%d",
            self.config.get("enabled", True),
            len(self.config.get("hard_terms", {}).get("hate_slurs", [])),
            len(self.config.get("bad_words", {})),
        )

        # Start background tasks
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(
                self._cleanup_old_data(), name="moderation-cleanup"
            )

        # Rehydrate the review queue from the database and start the decision
        # loop (contract section 2). Wrapped: a database problem must not stop
        # the moderation service from starting.
        try:
            await self._bootstrap_moderation_queue()
        except Exception as e:
            logger.warning("[Moderation] moderation_queue bootstrap failed (non-fatal): %s", e)
        if self._queue_task is None:
            self._queue_task = asyncio.create_task(
                self._moderation_queue_loop(), name="moderation-queue-loop"
            )

        if self.embed_logger:
            await self.embed_logger.log_system_event(
                title="Enterprise Moderation Started",
                description="Advanced AI-powered moderation system initialized successfully",
                level=LogLevel.SUCCESS,
                fields=[
                    ("Version", self.config.get("version", "unknown"), True),
                    ("Status", "🟢 Active" if self.config.get("enabled") else "🔴 Disabled", True),
                    ("Bad Word Categories", str(len(self.config.get("bad_words", {}))), True),
                    (
                        "Daily AI Limit",
                        str(self.config.get("limits", {}).get("daily_ai_limit", 500)),
                        True,
                    ),
                    (
                        "Anti-Raid",
                        (
                            "Enabled"
                            if self.config.get("anti_raid", {}).get("enabled")
                            else "Disabled"
                        ),
                        True,
                    ),
                    (
                        "Review Queue",
                        (
                            "Enabled"
                            if self.config.get("review_queues", {}).get("enabled")
                            else "Disabled"
                        ),
                        True,
                    ),
                ],
            )

        logger.info("Enterprise smart moderation service initialized")

    async def on_member_join(self, member: discord.Member):
        """Handle member joins for anti-raid detection (timezone-safe)"""
        if not self.config.get("anti_raid", {}).get("enabled", False):
            return

        current_time = time.time()
        anti_raid = self.config["anti_raid"]

        # Track join times
        self.user_join_times.append(current_time)

        # Clean old join times
        window = anti_raid.get("burst_window_seconds", 30)
        while self.user_join_times and current_time - self.user_join_times[0] > window:
            self.user_join_times.popleft()

        # Check for raid
        burst_threshold = anti_raid.get("burst_join_threshold", 8)
        if len(self.user_join_times) >= burst_threshold:
            await self._handle_raid_detection(member.guild)

        # Check new account age (timezone-aware)
        min_age_hours = anti_raid.get("new_account_min_age_hours", 12)
        now_utc = datetime.now(UTC)
        # member.created_at is aware (UTC) in discord.py
        try:
            account_age_hours = (now_utc - member.created_at).total_seconds() / 3600.0
        except Exception:
            # If for some reason created_at is missing/None, skip the check
            account_age_hours = min_age_hours

        if account_age_hours < min_age_hours:
            await self._handle_new_account(member, account_age_hours)

    def _normalize_for_slurs(self, text: str) -> str:
        """Lowercase, strip zero-width & non-alnum, fold simple leetspeak."""
        t = (text or "").casefold()
        # strip zero-width chars
        t = re.sub(r"[\u200B-\u200D\uFEFF]", "", t)
        # basic leet folding
        t = t.translate(
            str.maketrans(
                {
                    "0": "o",
                    "1": "i",
                    "3": "e",
                    "4": "a",
                    "5": "s",
                    "7": "t",
                    "$": "s",
                    "@": "a",
                    "!": "i",
                }
            )
        )
        # remove non-alphanum
        t = re.sub(r"[^a-z0-9]+", "", t)
        return t

    def _detect_pii(self, content: str) -> bool:
        """Instance wrapper around the pure detect_pii helper."""
        return detect_pii(content)

    async def on_reaction_add(self, reaction: discord.Reaction, user: discord.User):
        """Monitor reaction spam"""
        if user.bot:
            return

        current_time = time.time()
        user_id = str(user.id)
        max_reactions = self.config.get("limits", {}).get("max_reactions_per_min", 25)

        # Track reactions
        self.user_reaction_limits[user_id].append(current_time)

        # Clean old reactions (1 minute window)
        while (
            self.user_reaction_limits[user_id]
            and current_time - self.user_reaction_limits[user_id][0] > 60
        ):
            self.user_reaction_limits[user_id].popleft()

        # Check for spam
        if len(self.user_reaction_limits[user_id]) > max_reactions:
            await self._handle_reaction_spam(user, reaction.message.channel)

    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        """An edited message goes through moderation again.

        Without this listener the whole pipeline could be bypassed trivially:
        send a harmless message, wait for it to pass, then edit it into anything.
        Regex, hard-slur detection, AI and escalation all ran exclusively from
        ``on_message``, so nobody ever saw the edited content.

        Only an actual text change is checked: Discord also sends
        ``on_message_edit`` when a link preview unfurls or a message is pinned,
        where the content does not change, and forwarding that to moderation
        would mean an extra AI call for nothing.
        """
        try:
            if before.content == after.content:
                return
            await self.on_message(after)
        except Exception as e:
            logger.error("[Moderation] on_message_edit selhalo: %s", e)

    async def on_message(self, message: discord.Message):
        """
        Context-aware moderation pipeline.

        DESIGN (owner-mandated): regex / hard-terms are ONLY a cheap PRE-FILTER
        that decides whether to spend an AI call. The AI — which understands
        context, intent and language — is what DECIDES the action. A raw regex
        hit NEVER punishes on its own (regex can't tell a real insult from a
        quote, a discussion about the word, or another language).

        Flow:
          0) sanity
          1) BEHAVIOURAL fast-paths (rate-limit / spam / raid) stay rule-based —
             those are objective signals and need no AI.
          2) Rule analysis + hard-slur scan -> CANDIDATE detection (trigger only).
          3) Candidate -> call AI moderate_content() to judge CONTEXT.
          4) Action ONLY from the AI verdict (confidence-gated, severity != low).
             AI says appropriate -> NO action, quiet audit log ("AI cleared").
             AI unavailable / budget out / error -> review fallback, NO blind action.
        """
        # 0) sanity
        if message.author.bot:
            logger.debug("[Moderation] skip(bot): %s", message.author.id)
            return
        if not message.guild:
            logger.debug("[Moderation] skip(dm): %s", message.id)
            return
        if message.content is None:
            logger.warning("[Moderation] message.content is None — missing message_content intent?")
            return

        # 1) Detect a hard-slur candidate up front (regardless of exemptions) so
        #    we can still QUIETLY audit it later. This is detection only.
        hard_norm = self._normalize_for_slurs(message.content or "")
        hard_terms = self.config.get("hard_terms", {}).get("hate_slurs", [])
        hard_slur_hit = any(term in hard_norm for term in hard_terms)
        matched_hard_terms = [t for t in hard_terms if t in hard_norm]

        # 2) Should we moderate at all? (exemptions / length / cost gating). Hard
        #    slurs by an exempt author are still audited below, just never acted on.
        should_moderate = await self._should_moderate_message(message)
        if not should_moderate:
            if hard_slur_hit:
                # Exempt author (admin / whitelisted role / channel) said a slur:
                # we cannot/should not enforce, but the owner still wants an audit.
                skip_reason = await self._enforcement_skip_reason(message) or (
                    "přeskočeno: uživatel/kanál je vyňat z automoderace"
                )
                await self._audit_unenforced_candidate(
                    message, matched_hard_terms, ["hate_detected"], 50, skip_reason
                )
            else:
                logger.debug(
                    "[Moderation] skip(should=false): author=%s channel=%s content=%r",
                    message.author.id,
                    getattr(message.channel, "name", "?"),
                    (message.content or "")[:80],
                )
            return

        # 3) BEHAVIOURAL fast-path (rule-based, NO AI): rate-limit / duplicate /
        #    cross-channel spam / raid. Objective signals -> immediate rule action.
        if await self._check_rate_limiting(message):
            logger.info(
                "[Moderation] ratelimit-hit: author=%s channel=%s",
                message.author.id,
                getattr(message.channel, "name", "?"),
            )
            return

        # 4) Rule content analysis -> CANDIDATE (suspicion_score, violations).
        suspicion_score, violations = await self._analyze_message_content(message)
        is_candidate = suspicion_score > 0 or hard_slur_hit

        if not is_candidate:
            logger.debug(
                "[Moderation] pass(no-candidate): author=%s score=%s viol=%s",
                message.author.id,
                suspicion_score,
                violations,
            )
            return

        # 5) CANDIDATE -> the AI decides. Spend a bounded AI call to judge context.
        self._check_ai_daily_rollover()
        daily_limit = self.config.get("limits", {}).get("daily_ai_limit", 500)
        budget_left = self.ai_calls_today < daily_limit

        ai_result = None
        ai_failed = False
        if budget_left:
            self.ai_calls_today += 1
            try:
                ai_result = await moderate_message(message.content)
            except Exception as e:
                ai_failed = True
                logger.error("AI moderation failed: %s", e)
                if self.embed_logger:
                    await self.embed_logger.log_error(
                        service="Smart Moderation",
                        error=e,
                        context=f"AI moderation failed for message {message.id} by {message.author.id}",
                    )
        else:
            logger.info(
                "[Moderation] ai-budget-exhausted: author=%s score=%s viol=%s",
                message.author.id,
                suspicion_score,
                violations,
            )

        # 6) AI UNAVAILABLE (budget exhausted / transport error). Do NOT punish
        #    blindly from regex. Route to review so a human can look.
        #    Optional opt-in: hard_slur_act_without_ai lets the owner re-enable
        #    rule-only enforcement for hard slurs (default OFF per owner policy).
        if ai_result is None:
            ai_cfg = self.config.get("ai_moderation", {})
            act_without_ai = ai_cfg.get("hard_slur_act_without_ai", False)
            if hard_slur_hit and act_without_ai:
                await self._enforce_hard_slur_without_ai(
                    message, matched_hard_terms, violations, suspicion_score
                )
                return
            await self._review_candidate_without_ai(
                message,
                matched_hard_terms if hard_slur_hit else [],
                violations,
                suspicion_score,
                ai_failed=ai_failed,
            )
            return

        # 7) AI verdict available -> the AI DECIDES.
        if ai_result.get("is_appropriate", True):
            # Context is fine (quote / discussion / other language / reclaimed).
            # No action. Quiet audit so the owner has a trail, NOT a CRITICAL spam.
            await self._log_ai_cleared(
                message, matched_hard_terms, violations, suspicion_score, ai_result
            )
            return

        # AI confirmed an actual violation -> confidence-gated punitive path.
        await self._handle_inappropriate_content(message, ai_result, violations, suspicion_score)

    async def _log_ai_cleared(
        self,
        message: discord.Message,
        matched_terms: list[str],
        violations: list[str],
        suspicion_score: int,
        ai_result: dict,
    ):
        """
        Quiet audit when the regex pre-filter flagged a message but the AI judged
        the CONTEXT as fine (citation / meta-discussion / other language /
        reclaimed). No action is taken; we log at INFO/DEBUG (never CRITICAL) so
        the owner has an audit trail without spam.
        """
        term_str = ", ".join(matched_terms) if matched_terms else ", ".join(violations[:3]) or "n/a"
        reason = (ai_result.get("reason") or "")[:200]
        logger.info(
            "[Moderation] ai-cleared: regex matched %r but AI judged OK (author=%s, conf=%s): %s",
            term_str,
            message.author.id,
            ai_result.get("confidence"),
            reason,
        )
        if not self.embed_logger:
            return
        await self.embed_logger.log_custom(
            service="Smart Moderation",
            title="AI vyhodnotila jako OK (bez akce)",
            description=(
                f"Regex/pre-filtr zachytil podezřelý výraz u <@{message.author.id}>, "
                f"ale AI podle kontextu rozhodla, že je to v pořádku — žádná akce."
            ),
            level=LogLevel.INFO,
            fields={
                "Uživatel": f"{message.author} ({message.author.mention} | `{message.author.id}`)",
                "Kanál": getattr(message.channel, "mention", "?"),
                "Zachycený výraz": term_str,
                "Pravidla (pre-filtr)": ", ".join(violations[:6]) or "—",
                "AI verdikt": "is_appropriate=true",
                "AI confidence": str(ai_result.get("confidence")),
                "AI důvod": reason or "—",
                "Zpráva": self._escape_log_content(message.content or ""),
            },
        )

    async def _review_candidate_without_ai(
        self,
        message: discord.Message,
        matched_terms: list[str],
        violations: list[str],
        suspicion_score: int,
        *,
        ai_failed: bool,
    ):
        """
        AI is unavailable (budget exhausted or error). We refuse to punish from
        regex alone — instead the candidate is logged to the mod-log "⏳ ke
        kontrole (AI nedostupná)" and pushed to the manual review queue so a human
        decides. No autonomous action.
        """
        why = "AI chyba" if ai_failed else "AI rozpočet vyčerpán"
        term_str = ", ".join(matched_terms) if matched_terms else ", ".join(violations[:3]) or "n/a"
        all_violations = sorted(set(violations + (["hate_detected"] if matched_terms else [])))
        logger.info(
            "[Moderation] candidate-to-review (AI unavailable: %s): author=%s terms=%s viol=%s",
            why,
            message.author.id,
            term_str,
            all_violations,
        )

        # Always queue for human review (independent of the score threshold —
        # the whole point is that nobody decided yet).
        await self._queue_for_manual_review(message, all_violations, max(suspicion_score, 1))

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Smart Moderation",
                title="⏳ Ke kontrole (AI nedostupná)",
                description=(
                    f"Pre-filtr zachytil podezřelý obsah u <@{message.author.id}>, "
                    f"ale AI nemohla rozhodnout ({why}). **Žádná automatická akce** — "
                    f"čeká na ruční kontrolu."
                ),
                level=LogLevel.WARNING,
                fields={
                    "Uživatel": f"{message.author} ({message.author.mention} | `{message.author.id}`)",
                    "Kanál": getattr(message.channel, "mention", "?"),
                    "Zachycený výraz": term_str,
                    "Pravidla (pre-filtr)": ", ".join(all_violations[:6]) or "—",
                    "Rule score": str(suspicion_score),
                    "Důvod nedostupnosti": why,
                    "Zpráva": self._escape_log_content(message.content or ""),
                },
            )

    async def _audit_unenforced_candidate(
        self,
        message: discord.Message,
        matched_terms: list[str],
        violations: list[str],
        suspicion_score: int,
        skip_reason: str,
    ):
        """
        An exempt author (admin / whitelisted role / channel) tripped the
        pre-filter. We do not run the AI nor enforce, but the owner still wants a
        record that the bot saw it. Logged via the existing rich incident logger
        with a skip reason (no warning recorded, no action).
        """
        logger.info(
            "[Moderation] candidate DETECTED but unenforced: author=%s reason=%s",
            message.author.id,
            skip_reason,
        )
        warning = {
            "timestamp": datetime.now(UTC),
            "violations": sorted(set(violations + (["hate_detected"] if matched_terms else []))),
            "severity": "high" if matched_terms else "medium",
            "suspicion_score": max(suspicion_score, 50 if matched_terms else suspicion_score),
            "ai_reason": "Pre-filtr zachytil (AI nevolána — uživatel/kanál vyňat)",
            "source": "rule",
            "message_content": (message.content or "")[:200],
            "channel": getattr(message.channel, "name", "?"),
            "message_id": message.id,
        }
        if self.embed_logger:
            await self._log_moderation_incident(message, warning, "none", skip_reason=skip_reason)

    async def _enforce_hard_slur_without_ai(
        self,
        message: discord.Message,
        matched_terms: list[str],
        violations: list[str],
        suspicion_score: int,
    ):
        """
        Opt-in legacy path (config ai_moderation.hard_slur_act_without_ai=true):
        enforce on a hard-slur regex hit even when AI is unavailable. OFF by
        default per owner policy. Still goes through the central _execute_action
        gate (dry-run / human-in-loop respected).
        """
        skip_reason = await self._enforcement_skip_reason(message)
        all_violations = sorted({*violations, "hate_detected"})
        warning = {
            "timestamp": datetime.now(UTC),
            "violations": all_violations,
            "severity": "high",
            "suspicion_score": max(suspicion_score, 50),
            "ai_reason": "Hard slur (AI nedostupná, hard_slur_act_without_ai=true)",
            "source": "rule",
            "message_content": (message.content or "")[:200],
            "channel": getattr(message.channel, "name", "?"),
            "message_id": message.id,
        }
        if skip_reason:
            if self.embed_logger:
                await self._log_moderation_incident(
                    message, warning, "none", skip_reason=skip_reason
                )
            return
        user_id = str(message.author.id)
        warning_count = await self._record_warning(user_id, warning)
        action = self._determine_action("high", warning_count, all_violations)
        logger.info(
            "[Moderation] hard-slur (no-AI opt-in): author=%s action=%s",
            message.author.id,
            action,
        )
        await self._execute_action(message, action, warning)
        if self.embed_logger:
            await self._log_moderation_incident(message, warning, action)

    async def _should_moderate_message(self, message: discord.Message) -> bool:
        if message.author.bot or not message.guild:
            return False
        if not self.config.get("enabled", True):
            return False

        # Admins are exempt
        if message.author.guild_permissions.administrator:
            return False

        # Channel/role exemptions
        if message.channel.id in self.config.get("whitelisted_channels", []):
            return False
        if message.channel.id in self.config.get("blacklisted_channels", []):
            return True
        exempted_roles = self.config.get("exemptions", {}).get("roles_no_automod", [])
        if await self._has_role_name(message.author, exempted_roles):
            return False
        if await self._has_whitelisted_role(message.author):
            return False
        if await self._is_trusted_user(message.author):
            return False

        # Length checks – but don't skip if there is a violation
        limits = self.config.get("limits", {})
        content = message.content or ""
        min_len = limits.get("min_message_length", 15)
        max_len = limits.get("max_message_length", 1000)

        # If content is short but contains a bad word, still moderate
        if len(content) < min_len and not self._matches_any_bad_word(content):
            return False
        if len(content) > max_len:
            # too long is itself a format issue; let analyzer handle it
            return True

        return True

    async def _enforcement_skip_reason(self, message: discord.Message) -> str | None:
        """
        Decide whether a *detected* violation can actually be enforced against
        this author/channel. Returns a Czech skip-reason string when enforcement
        must be SKIPPED (but the detection should still be logged), or ``None``
        when the action can be carried out.

        For hard slurs we deliberately do NOT honour role-based automod
        exemptions (a slur is a slur). We only skip enforcement when:
          - moderation is globally disabled,
          - the channel is whitelisted,
          - the author is a Discord administrator (the bot cannot mute them),
          - the author's top role is >= the bot's top role (Discord refuses).
        """
        if not self.config.get("enabled", True):
            return "přeskočeno: moderace je vypnutá"

        if message.channel.id in self.config.get("whitelisted_channels", []):
            return "přeskočeno: whitelisted kanál"

        author = message.author
        if getattr(author, "guild_permissions", None) and author.guild_permissions.administrator:
            return "přeskočeno: administrátor (bot nemůže mutnout)"

        guild = message.guild
        bot_member = getattr(guild, "me", None) if guild else None
        try:
            target_top = author.top_role.position
            bot_top = bot_member.top_role.position if bot_member else None
        except Exception:
            target_top = bot_top = None
        if bot_top is not None and target_top is not None and target_top >= bot_top:
            return "nelze: cíl má vyšší/stejnou roli než bot"

        return None

    async def _check_rate_limiting(self, message: discord.Message) -> bool:
        """Check various rate limits and spam patterns"""
        user_id = str(message.author.id)
        current_time = time.time()
        content_hash = hashlib.md5(message.content.encode()).hexdigest()
        limits = self.config.get("limits", {})

        # Message rate limiting (10 second window)
        self.user_rate_limits[user_id].append(current_time)
        while (
            self.user_rate_limits[user_id] and current_time - self.user_rate_limits[user_id][0] > 10
        ):
            self.user_rate_limits[user_id].popleft()

        if len(self.user_rate_limits[user_id]) > limits.get("max_messages_per_10s", 7):
            await self._handle_message_spam(message)
            return True

        # Duplicate message detection
        message_data = {
            "content_hash": content_hash,
            "timestamp": current_time,
            "channel_id": message.channel.id,
        }

        if user_id not in self.user_message_history:
            self.user_message_history[user_id] = deque(maxlen=50)

        self.user_message_history[user_id].append(message_data)

        # Check for duplicate messages
        duplicate_window = limits.get("duplicate_message_window_sec", 45)
        duplicate_threshold = limits.get("duplicate_message_threshold", 3)

        recent_messages = [
            msg
            for msg in self.user_message_history[user_id]
            if current_time - msg["timestamp"] < duplicate_window
        ]

        duplicate_count = sum(1 for msg in recent_messages if msg["content_hash"] == content_hash)

        if duplicate_count >= duplicate_threshold:
            await self._handle_duplicate_spam(message)
            return True

        # Cross-channel identical-message spam (same content blasted to several
        # channels at once) -> immediate mute + raid fast-path.
        cc_cfg = self.config.get("cross_channel_spam", {})
        if cc_cfg.get("enabled", True):
            norm_content = normalize_spam_content(message.content or "")
            self.user_cross_channel[user_id].append(
                (message.channel.id, norm_content, current_time)
            )
            window = cc_cfg.get("window_seconds", limits.get("cross_channel_spam_window_sec", 20))
            threshold = cc_cfg.get(
                "channels_threshold", limits.get("cross_channel_spam_channels", 3)
            )
            min_len = cc_cfg.get("fuzzy_min_length", 12)

            # Prune stale events to keep the deque small.
            while (
                self.user_cross_channel[user_id]
                and current_time - self.user_cross_channel[user_id][0][2] > window
            ):
                self.user_cross_channel[user_id].popleft()

            if detect_cross_channel_spam(
                list(self.user_cross_channel[user_id]),
                content=message.content or "",
                now=current_time,
                window_seconds=window,
                channels_threshold=threshold,
                min_length=min_len,
            ):
                await self._handle_cross_channel_spam(message)
                return True

        return False

    async def _analyze_message_content(self, message: discord.Message) -> tuple[int, list[str]]:
        """Comprehensive content analysis using regex + normalized hard terms."""
        content = message.content or ""
        suspicion_score = 0
        violations: list[str] = []
        weights = self.config.get("suspicion_weights", {})

        # Bad words by categories (regex)
        bad_words = self.config.get("bad_words", {})
        for category, _ in bad_words.items():
            regex_key = f"bad_words_{category}"
            if regex_key in self.compiled_regex:
                for pattern in self.compiled_regex[regex_key]:
                    if pattern.search(content):
                        suspicion_score += weights.get("bad_word", 10)
                        violations.append(f"{category}_detected")
                        break

        # Normalized hard slurs (immediate strong signal)
        norm = self._normalize_for_slurs(content)
        hard_terms = self.config.get("hard_terms", {}).get("hate_slurs", [])
        if any(term in norm for term in hard_terms):
            suspicion_score = max(suspicion_score, 50)
            if "hate_detected" not in violations:
                violations.append("hate_detected")

        # Invite / URL / PII / zalgo (existing logic)
        format_detectors = self.config.get("format_detectors", {})
        if "invite_regex" in format_detectors:
            invite_pattern = self.compiled_regex.get("format_invite_regex")
            if (
                invite_pattern
                and invite_pattern.search(content)
                and not await self._is_invite_allowed(message)
            ):
                suspicion_score += weights.get("invite_link", 7)
                violations.append("invite_link")

        if "url_regex" in format_detectors:
            url_pattern = self.compiled_regex.get("format_url_regex")
            if url_pattern:
                urls = url_pattern.findall(content)
                for url in urls:
                    if await self._is_suspicious_url(url):
                        suspicion_score += weights.get("suspicious_link", 6)
                        violations.append("suspicious_link")

        # PII detection is REVIEW-ONLY: it must never drive an automatic ban/timeout.
        # It only contributes a small score and a violation that the action logic
        # treats as non-punitive (see review_only_violations).
        if self._detect_pii(content):
            suspicion_score += weights.get("personal_data_leak", 10)
            violations.append("personal_data_leak")

        zalgo_pattern = self.compiled_regex.get("format_zalgo_regex")
        if zalgo_pattern and len(zalgo_pattern.findall(content)) > self.config.get(
            "limits", {}
        ).get("zalgo_threshold", 6):
            suspicion_score += weights.get("zalgo_text", 3)
            violations.append("zalgo_text")

        # Message format (as you already do)
        violations.extend(self._analyze_message_format(message, content))
        for v in ["excessive_caps", "emoji_spam", "mention_spam", "mass_spoiler"]:
            if v in violations:
                suspicion_score += weights.get(v, 3)

        return suspicion_score, violations

    def _analyze_message_format(self, message: discord.Message, content: str) -> list[str]:
        """Analyze message format for violations"""
        violations = []
        limits = self.config.get("limits", {})

        # Caps lock analysis
        if len(content) > 10:
            caps_ratio = sum(1 for c in content if c.isupper()) / len(content)
            if caps_ratio > limits.get("capslock_ratio_warn", 0.7):
                violations.append("excessive_caps")

        # Mention analysis
        mention_count = (
            len(message.mentions) + len(message.role_mentions) + len(message.channel_mentions)
        )
        if mention_count > limits.get("max_mentions_per_message", 5):
            violations.append("mention_spam")

        # Emoji analysis
        #
        # This used to count `ord(c) > 127`, which is plain wrong on a CZECH
        # server: á(225), č(269), ř(345), š(353), ž(382); all diacritics land
        # above 127. A longer Czech sentence thus exceeded the 20 "emoji" limit,
        # got a suspicion score, became a candidate and **burned one of the 500
        # daily AI calls**. Once the budget ran out, real offences were no
        # longer judged by the AI and only went to the queue. The server's own
        # language degraded moderation.
        emoji_count = _count_emoji(content)
        if emoji_count > limits.get("max_emojis_per_message", 20):
            violations.append("emoji_spam")

        # Spoiler analysis
        spoiler_count = content.count("||")
        if spoiler_count > len(content) * limits.get("spoiler_max_ratio", 0.5):
            violations.append("mass_spoiler")

        # Line count
        line_count = len(content.split("\n"))
        if line_count > limits.get("max_lines_per_message", 12):
            violations.append("excessive_lines")

        return violations

    async def _is_invite_allowed(self, message: discord.Message) -> bool:
        """Check if invite links are allowed"""
        link_policy = self.config.get("link_policy", {})

        if link_policy.get("block_all_invites", True):
            allowed_channels = link_policy.get("allow_invites_in_channels", [])
            return message.channel.id in allowed_channels

        return True

    async def _is_suspicious_url(self, url: str) -> bool:
        """Analyze URL for suspicious characteristics"""
        link_policy = self.config.get("link_policy", {})

        try:
            parsed_url = urllib.parse.urlparse(url.lower())
            domain = parsed_url.netloc

            # Check blocked domains
            blocked_domains = link_policy.get("block_domains", [])
            for blocked in blocked_domains:
                if re.match(blocked.replace("*", ".*"), domain):
                    return True

            # Check allowed domains
            allowed_domains = link_policy.get("allow_domains", [])
            if allowed_domains:
                return all(
                    not domain.endswith(allowed.lower()) for allowed in allowed_domains
                )  # Not in whitelist

            # Check URL shorteners
            if link_policy.get("block_url_shorteners", True):
                shorteners = link_policy.get("shortener_domains", [])
                if any(domain.endswith(shortener) for shortener in shorteners):
                    return True

            # Check suspicious TLDs
            suspicious_tlds = link_policy.get("block_suspicious_tlds", [])
            if any(domain.endswith(f".{tld}") for tld in suspicious_tlds):
                return True

        except Exception as e:
            logger.warning(f"URL analysis failed for {url}: {e}")
            return True  # Treat unparseable URLs as suspicious

        return False

    @staticmethod
    def ai_action_allowed(ai_result: dict, threshold: float) -> bool:
        """
        Pure gate: an AI verdict may drive a punitive action only when
        - it is flagged inappropriate, AND
        - confidence >= threshold, AND
        - severity is not 'low', AND
        - at least one category/violation is present (a concrete match).
        Otherwise -> no action (safe).
        """
        if ai_result.get("is_appropriate", True):
            return False
        try:
            confidence = float(ai_result.get("confidence", 0.0))
        except (TypeError, ValueError):
            return False
        if confidence < threshold:
            return False
        if str(ai_result.get("severity", "low")).lower() == "low":
            return False
        categories = ai_result.get("categories") or ai_result.get("violations") or []
        return bool(categories)

    async def _handle_inappropriate_content(
        self, message: discord.Message, ai_result: dict, violations: list[str], suspicion_score: int
    ):
        """Handle content flagged by AI as inappropriate (confidence-gated)."""
        try:
            threshold = Config().mod_ai_confidence_threshold
        except Exception:
            threshold = 0.85

        # Confidence / severity / category gate — refuse to act on weak verdicts.
        if not self.ai_action_allowed(ai_result, threshold):
            logger.info(
                "[Moderation] ai-verdict-below-threshold: author=%s conf=%s sev=%s -> no action",
                message.author.id,
                ai_result.get("confidence"),
                ai_result.get("severity"),
            )
            manual_thr = self.config.get("review_queues", {}).get(
                "manual_review_required_threshold", 12
            )
            if suspicion_score >= manual_thr:
                await self._queue_for_manual_review(message, violations, suspicion_score)
            return

        user_id = str(message.author.id)
        severity = self._determine_severity(
            violations + ai_result.get("categories", ai_result.get("violations", [])),
            ai_result.get("severity", "low"),
        )

        warning = {
            "timestamp": datetime.now(UTC),
            "violations": violations + ai_result.get("categories", ai_result.get("violations", [])),
            "severity": severity,
            "suspicion_score": suspicion_score,
            "ai_reason": ai_result.get("reason", ""),
            "ai_confidence": ai_result.get("confidence"),
            "source": "AI",
            "message_content": (message.content or "")[:200],
            "channel": getattr(message.channel, "name", "?"),
            "message_id": message.id,
        }

        # Counter = this process + whatever survived the last restart.
        warning_count = await self._record_warning(user_id, warning)

        action = self._determine_action(severity, warning_count, warning["violations"])
        await self._execute_action(message, action, warning)

        if self.embed_logger:
            await self._log_moderation_incident(message, warning, action)

    @staticmethod
    def determine_severity(
        violations: list[str],
        ai_severity: str,
        severity_mapping: dict,
        review_only: list[str] | None = None,
    ) -> str:
        """
        Pure severity resolver.

        Violation names are normalized (the '_detected' suffix is stripped) before
        comparing against the config severity_mapping keys, fixing the historical
        name mismatch where '{cat}_detected' never matched 'hate_speech' etc.

        review_only violations (PII) are explicitly excluded from raising severity:
        they can NEVER produce high/medium on their own.
        """
        review_only = review_only or []
        norm = [normalize_violation(v) for v in (violations or [])]
        # Strip review-only violations from severity consideration entirely.
        norm_considered = [v for v in norm if v not in review_only]

        high = severity_mapping.get("high", [])
        if any(v in high for v in norm_considered):
            return "high"

        medium = severity_mapping.get("medium", [])
        if any(v in medium for v in norm_considered):
            return "medium"

        if ai_severity in ("high", "medium", "low"):
            return ai_severity

        return "low"

    def _determine_severity(self, violations: list[str], ai_severity: str) -> str:
        return self.determine_severity(
            violations,
            ai_severity,
            self.config.get("severity_mapping", {}),
            self.config.get("review_only_violations", []),
        )

    # Default escalating timeout ladder (seconds): 10m -> 1h -> 6h -> 24h -> 3d -> 7d.
    DEFAULT_ESCALATION_TIMEOUTS: ClassVar[list[int]] = [600, 3600, 21600, 86400, 259200, 604800]

    @staticmethod
    def escalation_timeout_seconds(step: int, timeouts: list[int] | None = None) -> int:
        """
        Resolve the timeout length (seconds) for a 0-based ladder ``step``.

        The ladder is clamped at both ends: a negative step yields the first
        rung, a step past the end yields the last rung. The result is always
        clamped to Discord's 28-day maximum timeout.
        """
        ladder = list(timeouts or SmartModerationService.DEFAULT_ESCALATION_TIMEOUTS)
        if not ladder:
            ladder = list(SmartModerationService.DEFAULT_ESCALATION_TIMEOUTS)
        idx = max(0, min(step, len(ladder) - 1))
        return min(int(ladder[idx]), MAX_TIMEOUT_SECONDS)

    @staticmethod
    def determine_action(
        severity: str,
        warning_count: int,
        violations: list[str],
        escalation: dict,
        review_only: list[str] | None = None,
        *,
        is_spam: bool = False,
        timeouts: list[int] | None = None,
        kick_threshold: int | None = None,
        ban_threshold: int | None = None,
    ) -> str:
        """
        Pure, MUTE-FIRST action resolver. Returns one of:
          - "review_only"        -> no punishment (PII etc.)
          - "dm_warning"         -> low severity only (+ delete)
          - "timeout:<seconds>"  -> escalating mute (primary action)
          - "kick"               -> human-in-loop, only at kick_threshold
          - "ban"                -> human-in-loop, only on extreme conditions
                                    or at ban_threshold

        Policy (owner-mandated):
        - The PRIMARY punitive action for medium/high severity is an escalating
          TIMEOUT (mute). A single high-severity offence (e.g. a hate slur) is a
          LONG mute, never an automatic ban/kick.
        - The mute length escalates with ``warning_count`` along the
          ``escalation_timeouts`` ladder. High severity / spam start higher on
          the ladder than medium severity.
        - KICK only when ``warning_count >= kick_threshold``.
        - BAN only when an extreme condition is actually present (weapons /
          raid) OR ``warning_count >= ban_threshold``. A single slur is NOT an
          extreme condition.

        Safety invariants preserved:
        - PII / review-only violations alone -> "review_only".
        - low severity escalates at most to a DM warning (never a mute) unless
          flagged as spam.
        - ban/kick are recommendations only; enforcement is human-in-loop.
        """
        review_only = review_only or []
        norm = [normalize_violation(v) for v in (violations or [])]
        considered = [v for v in norm if v not in review_only]

        # If the only thing present is review-only (PII), never punish.
        if norm and not considered:
            return "review_only"

        # Resolve thresholds (explicit args override config).
        if kick_threshold is None:
            kick_threshold = escalation.get("kick_threshold", 6)
        if ban_threshold is None:
            ban_threshold = escalation.get("ban_threshold", 10)

        # Extreme conditions (e.g. weapons_violence / raid) — explicit, opt-in,
        # present now. These are the ONLY content triggers for an automatic ban
        # recommendation. A single slur is deliberately NOT here.
        extreme = escalation.get("extreme_action", {})
        for condition, enabled in extreme.get("conditions", {}).items():
            if enabled and condition in considered:
                return extreme.get("action", "ban")

        high_start = escalation.get("high_start_step", 2)
        medium_start = escalation.get("medium_start_step", 0)
        spam_start = escalation.get("spam_start_step", 1)

        # severity == "low": no mute (and no kick/ban) unless this is a spam
        # signal. A benign low-severity message must NEVER be escalated by a
        # stale warning history — the most that may happen is a DM warning.
        is_punishable = severity in ("high", "medium") or is_spam
        if not is_punishable:
            return escalation.get("light_action", {}).get("action", "dm_warning")

        # Human-in-loop hard ceilings driven by accumulated warnings. These only
        # apply once the current message is itself punishable (above).
        if warning_count >= ban_threshold:
            return "ban"
        if warning_count >= kick_threshold:
            return "kick"

        # --- MUTE-FIRST escalating timeout below this line ---------------------
        # Low severity that reached here only via the spam flag.
        if severity not in ("high", "medium"):
            step = max(spam_start, warning_count - 1)
            return f"timeout:{SmartModerationService.escalation_timeout_seconds(step, timeouts)}"

        # Pick a base rung from the severity; spam may bump it up.
        base = high_start if severity == "high" else medium_start
        if is_spam:
            base = max(base, spam_start)

        # Each prior warning advances one rung up the ladder.
        step = base + max(0, warning_count - 1)
        seconds = SmartModerationService.escalation_timeout_seconds(step, timeouts)
        return f"timeout:{seconds}"

    def _determine_action(
        self,
        severity: str,
        warning_count: int,
        violations: list[str],
        *,
        is_spam: bool = False,
    ) -> str:
        escalation = self.config.get("escalation_rules", {})
        return self.determine_action(
            severity,
            warning_count,
            violations,
            escalation,
            self.config.get("review_only_violations", []),
            is_spam=is_spam,
            timeouts=self.config.get("escalation_timeouts"),
            kick_threshold=self.config.get("kick_threshold", escalation.get("kick_threshold", 6)),
            ban_threshold=self.config.get("ban_threshold", escalation.get("ban_threshold", 10)),
        )

    def _is_dry_run(self) -> bool:
        """
        Dry-run is on if:
          - a runtime override (set via /dryrun) is active, OR
          - the JSON config requests it, OR
          - the env flag requests it.

        The runtime override (when not None) takes precedence over config/env so
        an admin can flip shadow mode at runtime without editing .env + restart.
        """
        if self._dry_run_override is not None:
            return bool(self._dry_run_override)
        try:
            cfg = Config()
            env_flag = cfg.mod_dry_run
        except Exception:
            env_flag = True  # fail safe
        return bool(self.config.get("dry_run", False) or env_flag)

    def set_dry_run(self, enabled: bool | None) -> bool:
        """
        Set (or clear, with None) the runtime dry-run override.

        Returns the effective dry-run state after applying the override. Pass
        None to clear the override and fall back to config/env again.
        """
        self._dry_run_override = None if enabled is None else bool(enabled)
        effective = self._is_dry_run()
        logger.info(
            "[Moderation] dry-run override set to %s (effective=%s)",
            self._dry_run_override,
            effective,
        )
        return effective

    def get_runtime_status(self) -> dict:
        """Lightweight runtime view for /modconfig (no heavy config dump)."""
        try:
            threshold = Config().mod_ai_confidence_threshold
        except Exception:
            threshold = 0.85
        limits = self.config.get("limits", {})
        return {
            "enabled": self.config.get("enabled", False),
            "version": self.config.get("version", "unknown"),
            "dry_run_effective": self._is_dry_run(),
            "dry_run_override": self._dry_run_override,
            "dry_run_config": self.config.get("dry_run", False),
            "ai_confidence_threshold": threshold,
            "daily_ai_limit": limits.get("daily_ai_limit", 500),
            "ai_calls_today": self.ai_calls_today,
            "warning_threshold": self.config.get("warning_threshold", 3),
            "anti_raid_enabled": self.config.get("anti_raid", {}).get("enabled", False),
            "review_queue_size": len(self.review_queue),
            "bad_word_categories": len(self.config.get("bad_words", {})),
        }

    async def _get_mod_log_channel(self):
        """Resolve the mod-log channel for dry-run / human-in-the-loop embeds."""
        if not self.bot:
            return None
        try:
            channel_id = Config().mod_log_channel_id
        except Exception:
            channel_id = 0
        if not channel_id:
            channel_id = self.config.get("logging", {}).get("modlog_channel_id", 0)
        if not channel_id:
            return None
        try:
            return self.bot.get_channel(int(channel_id))
        except Exception:
            return None

    async def _log_dry_run(self, message: discord.Message, action: str, warning: dict):
        """Emit a '[DRY-RUN] BY UDĚLAL' record instead of taking a real action."""
        reason = ", ".join(warning.get("violations", [])[:3]) or "n/a"
        source = warning.get("source", "rule")
        conf = warning.get("ai_confidence")
        conf_str = f", conf={conf:.2f}" if isinstance(conf, (int, float)) else ""
        text = (
            f"[DRY-RUN] BY UDĚLAL: {action} uživateli <@{message.author.id}> "
            f"důvod: {reason} ({source}{conf_str})"
        )
        logger.info(
            "[Moderation][DRY-RUN] action=%s user=%s reason=%s", action, message.author.id, reason
        )
        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Smart Moderation",
                title="[DRY-RUN] Akce by byla provedena",
                description=text,
                level=LogLevel.WARNING,
                fields={
                    "User": f"<@{message.author.id}>",
                    "Action": action,
                    "Reason": reason,
                    "Source": source + conf_str,
                    "Severity": warning.get("severity", "unknown"),
                    "Channel": getattr(message.channel, "mention", "?"),
                },
            )
        ch = await self._get_mod_log_channel()
        if ch:
            with contextlib.suppress(Exception):
                await ch.send(text)

    async def _execute_action(self, message: discord.Message, action: str, warning: dict):
        """
        Execute (or, in dry-run, only log) the determined moderation action.

        This is the single central gate for ALL punitive actions. In dry-run mode
        NOTHING destructive happens (no delete/timeout/kick/ban) — only a log entry.
        Ban and kick additionally go through human-in-the-loop confirmation.
        """
        actions_config = self.config.get("actions", {})

        # Offences are recorded only when something really happened to the
        # user (below), never for review_only or dry-run: the record is now
        # also posted to the public Hall of Shame channel.

        # review_only: never punitive. Queue for manual review, do not delete on punishment path.
        if action == "review_only":
            await self._queue_for_manual_review(
                message, warning.get("violations", []), warning.get("suspicion_score", 0)
            )
            return

        dry_run = self._is_dry_run()

        if dry_run:
            await self._log_dry_run(message, action, warning)
            return

        # --- Real enforcement below this line ---
        try:
            if actions_config.get("delete_message", True):
                await message.delete()
        except discord.NotFound:
            pass
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Smart Moderation",
                    error=e,
                    context=f"Failed to delete message {message.id}",
                )

        if action == "dm_warning":
            await self._send_warning_dm(message, warning)
            await self._persist_warning(message, action, warning)

        elif action.startswith("timeout:"):
            # MUTE-FIRST: escalating timeout. Duration is baked into the action
            # string (seconds) by determine_action. Clamp to Discord's limit.
            try:
                seconds = int(action.split(":", 1)[1])
            except (ValueError, IndexError):
                seconds = self.escalation_timeout_seconds(0)
            seconds = max(1, min(seconds, MAX_TIMEOUT_SECONDS))
            if await self._timeout_user(message, timedelta(seconds=seconds), warning):
                await self._persist_warning(message, f"timeout:{seconds}", warning)

        elif action == "kick":
            # Kick requires human confirmation (no autonomous kick).
            await self._request_human_action(message, "kick", warning)

        elif action == "ban":
            # Ban requires human confirmation (no autonomous ban).
            await self._request_human_action(message, "ban", warning)

    async def _request_human_action(self, message: discord.Message, kind: str, warning: dict):
        """
        Human-in-the-loop: post a Confirm/Dismiss embed to staff instead of
        autonomously banning/kicking. Falls back to a plain log if the view or
        channel is unavailable.
        """
        reason = ", ".join(warning.get("violations", [])[:5]) or "n/a"
        ch = await self._get_mod_log_channel()

        view = _StaffActionView(self, message.author, kind, warning)
        body = (
            f"Doporučená akce **{kind.upper()}** pro <@{message.author.id}>\n"
            f"Důvod: {reason}\nObsah: {warning.get('message_content', '')[:150]}"
        )
        sent = False
        if ch:
            try:
                await ch.send(body, view=view)
                sent = True
            except Exception:
                sent = False

        if not sent and self.embed_logger:
            await self.embed_logger.log_custom(
                service="Smart Moderation",
                title=f"Manual {kind} review required",
                description=body,
                level=LogLevel.CRITICAL,
                fields={
                    "User": f"<@{message.author.id}>",
                    "Proposed Action": kind,
                    "Reason": reason,
                },
            )

    async def _persist_warning(self, message: discord.Message, action: str, warning: dict):
        """
        Persist the warning to the existing shame_* tables. Graceful no-op when
        the DB pool is unavailable (never raises).
        """
        from .shame_service import kind_for_moderation_action, record_action

        kind = kind_for_moderation_action(action)
        if kind is None:
            # review_only / none: nothing happened to the user, so it is not
            # an offence (it used to be stored as a warning).
            return
        reason = ", ".join(warning.get("violations", [])[:5]) or warning.get("ai_reason", "")
        label = None
        if action.startswith("timeout:"):
            label = f"Timeout {action.split(':', 1)[1]}"
        await record_action(
            getattr(self, "bot", None),
            user=message.author,
            kind=kind,
            reason=reason,
            channel_id=getattr(message.channel, "id", None),
            content=message.content or "",
            rule=f"Automatická moderace: {reason}" if reason else "Automatická moderace",
            action_label=label,
        )

    async def _send_warning_dm(self, message: discord.Message, warning: dict):
        """Send warning via DM"""
        template = self.config.get("actions", {}).get(
            "dm_warning_template",
            "Hey {user}, your message in {channel} broke our server rules ({reason}). Please keep it civil.",
        )

        warning_text = template.format(
            user=message.author.mention,
            channel=message.channel.mention,
            reason=", ".join(warning["violations"][:3]),  # First 3 violations
        )

        try:
            await message.author.send(warning_text)

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Smart Moderation",
                    title="Warning DM Sent",
                    description=f"Warning message sent to <@{message.author.id}>",
                    level=LogLevel.INFO,
                    fields={
                        "User": f"<@{message.author.id}>",
                        "Channel": message.channel.mention,
                        "Violations": ", ".join(warning["violations"][:3]),
                        "Method": "Direct Message",
                    },
                )

        except discord.Forbidden:
            # If can't DM, send public warning
            public_template = self.config.get("actions", {}).get(
                "public_warning_template", "{user}, please follow the rules. Reason: {reason}"
            )

            public_warning = public_template.format(
                user=message.author.mention, reason=", ".join(warning["violations"][:2])
            )

            try:
                await message.channel.send(public_warning, delete_after=30)

                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="Smart Moderation",
                        title="Public Warning Sent",
                        description=f"Warning message posted publicly for <@{message.author.id}> (DM failed)",
                        level=LogLevel.WARNING,
                        fields={
                            "User": f"<@{message.author.id}>",
                            "Channel": message.channel.mention,
                            "Violations": ", ".join(warning["violations"][:2]),
                            "Method": "Public (DM failed)",
                        },
                    )
            except Exception as e:
                if self.embed_logger:
                    await self.embed_logger.log_error(
                        service="Smart Moderation",
                        error=e,
                        context=f"Failed to send warning to {message.author.id}",
                    )

    async def _timeout_user(
        self, message: discord.Message, duration: timedelta, warning: dict
    ) -> bool:
        """Timeout user with explanation. True when the timeout was applied."""
        try:
            until = datetime.now(UTC) + duration
            await message.author.timeout(
                until, reason=f"Auto-moderation: {', '.join(warning['violations'][:3])}"
            )

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Smart Moderation",
                    title="User Timed Out",
                    description=f"<@{message.author.id}> has been timed out",
                    level=LogLevel.WARNING,
                    fields={
                        "User": f"<@{message.author.id}>",
                        "Duration": f"{duration.total_seconds()//60} minutes",
                        "Reason": ", ".join(warning["violations"][:3]),
                        "Channel": message.channel.mention,
                        "Until": until.strftime("%Y-%m-%d %H:%M UTC"),
                    },
                )

            # Generate explanation with AI
            try:
                explanation = await ask_ai(
                    prompt=f"Explain why a user was timed out for {duration.total_seconds()//60} minutes for: {', '.join(warning['violations'])}",
                    system_context="Be educational but firm. Explain the rules clearly.",
                    max_length=200,
                )

                await message.channel.send(
                    f"{message.author.mention} has been timed out for {duration.total_seconds()//60} minutes.\n{explanation}",
                    delete_after=60,
                )
            except Exception as e:
                await message.channel.send(
                    f"{message.author.mention} has been timed out for {duration.total_seconds()//60} minutes.",
                    delete_after=60,
                )
                if self.embed_logger:
                    await self.embed_logger.log_error(
                        service="Smart Moderation",
                        error=e,
                        context="Failed to generate timeout explanation with AI",
                    )
            return True

        except discord.Forbidden:
            logger.warning(f"Cannot timeout user {message.author.id} - insufficient permissions")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Smart Moderation",
                    error=Exception("Insufficient permissions to timeout user"),
                    context=f"Cannot timeout user {message.author.id}",
                )
            return False

    async def _kick_user(self, message: discord.Message, warning: dict):
        """Kick user from server"""
        try:
            await message.author.kick(reason=f"Auto-moderation: {', '.join(warning['violations'])}")
            await message.channel.send(
                f"{message.author.mention} has been removed from the server for repeated rule violations."
            )

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Smart Moderation",
                    title="User Kicked",
                    description=f"<@{message.author.id}> has been kicked from the server",
                    level=LogLevel.ERROR,
                    fields={
                        "User": f"{message.author.name}#{message.author.discriminator} ({message.author.id})",
                        "Reason": ", ".join(warning["violations"]),
                        "Channel": message.channel.mention,
                        "Action": "Kicked for repeated violations",
                    },
                )

        except discord.Forbidden:
            logger.warning(f"Cannot kick user {message.author.id} - insufficient permissions")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Smart Moderation",
                    error=Exception("Insufficient permissions to kick user"),
                    context=f"Cannot kick user {message.author.id}",
                )

    async def _ban_user(self, message: discord.Message, warning: dict):
        """Ban user and report to staff"""
        try:
            await message.author.ban(
                reason=f"Auto-moderation: {', '.join(warning['violations'])}", delete_message_days=1
            )
            await message.channel.send(
                f"{message.author.mention} has been banned for severe rule violations."
            )

            # Notify staff
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Emergency Moderation",
                    title="🚨 User Banned - Manual Review Required",
                    description="User automatically banned for severe violations",
                    level=LogLevel.CRITICAL,
                    fields={
                        "User": f"{message.author.name}#{message.author.discriminator} ({message.author.id})",
                        "Violations": ", ".join(warning["violations"]),
                        "Message Content": (
                            warning["message_content"][:100] + "..."
                            if len(warning["message_content"]) > 100
                            else warning["message_content"]
                        ),
                        "Channel": message.channel.mention,
                        "Action Required": "Review ban and consider reporting to Discord Trust & Safety",
                        "Severity": warning.get("severity", "unknown"),
                    },
                )

        except discord.Forbidden:
            logger.error(f"Cannot ban user {message.author.id} - insufficient permissions")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Smart Moderation",
                    error=Exception("Insufficient permissions to ban user"),
                    context=f"Cannot ban user {message.author.id} for severe violations",
                )

    @staticmethod
    def _escape_log_content(text: str, limit: int = 300) -> str:
        """
        Make user content safe to render inside a log embed: trim to ``limit``
        chars and neutralise @everyone/@here and raw mentions so the log itself
        never pings anyone.
        """
        snippet = (text or "")[:limit]
        if not snippet:
            return "*(prázdná zpráva)*"
        # Break pings with a zero-width space after the trigger char.
        snippet = snippet.replace("@", "@​").replace("<", "<​")
        return snippet

    async def _log_moderation_incident(
        self,
        message: discord.Message,
        warning: dict,
        action: str,
        skip_reason: str | None = None,
    ):
        """
        Log a detailed moderation incident (Czech labels).

        Logs BOTH enforced actions and detected-but-skipped cases. When
        ``skip_reason`` is provided no action was taken (e.g. the author is an
        admin / has a whitelisted role / posted in a whitelisted channel) — the
        detection is recorded anyway so the owner can see the bot caught it.
        """
        if not self.embed_logger:
            return

        severity = warning.get("severity", "low")
        # Skipped detections are escalated visually (CRITICAL) so they stand out.
        if skip_reason:
            level = LogLevel.CRITICAL
        else:
            level = {
                "low": LogLevel.INFO,
                "medium": LogLevel.WARNING,
                "high": LogLevel.ERROR,
            }.get(severity, LogLevel.WARNING)

        author = message.author
        channel = message.channel
        channel_name = getattr(channel, "name", "?")
        channel_ref = getattr(channel, "mention", f"#{channel_name}")

        ai_reason = warning.get("ai_reason") or ""
        if len(ai_reason) > 200:
            ai_reason = ai_reason[:200] + "..."
        source = warning.get("source", "rule")
        reason_text = f"zdroj: {source}" + (f" — {ai_reason}" if ai_reason else "")

        if skip_reason:
            title = f"Zachyceno (BEZ AKCE) — {str(severity).title()} závažnost"
            description = (
                f"Porušení **zachyceno**, ale akce nebyla provedena u "
                f"<@{author.id}> ({skip_reason})."
            )
            action_field = f"⛔ {skip_reason}"
        else:
            title = f"Obsah moderován — {str(severity).title()} závažnost"
            description = f"Automatická moderační akce proti <@{author.id}>."
            action_field = action.replace("_", " ").title() if action else "—"

        fields = {
            "Kanál": f"#{channel_name} ({channel_ref})",
            "Uživatel": f"{author} ({author.mention} | `{author.id}`)",
            "Zpráva": self._escape_log_content(warning.get("message_content", "")),
            "Kategorie/Porušení": ", ".join(warning.get("violations", [])[:8]) or "—",
            "Závažnost": str(severity).title(),
            "Rule score": str(warning.get("suspicion_score", 0)),
            "Důvod (reasoning)": reason_text,
            "Akce": action_field,
            "Warning count": str(self.warning_count(author.id)),
            "Message ID": str(message.id),
        }

        await self.embed_logger.log_custom(
            service="Smart Moderation",
            title=title,
            description=description,
            level=level,
            fields=fields,
            # A detection that led to no action is not an event to react to.
            #
            # `level` is computed from severity before we know the user or
            # channel is exempt from automod, so "high" went to Discord as ERROR
            # and passed every profile. Within ten minutes the same slur was
            # posted to the log channel three more times without anything being
            # done about it.
            #
            # An automod exemption is intentional configuration. A bot doing
            # what it was told is not news; it remains traceable on the web.
            jen_web=bool(skip_reason),
        )

    async def _has_whitelisted_role(self, member: discord.Member) -> bool:
        """Check if user has whitelisted roles"""
        whitelisted_roles = self.config.get("whitelisted_roles", [])
        return await self._has_role_name(member, whitelisted_roles)

    async def _has_role_name(self, member: discord.Member, role_names: list[str]) -> bool:
        """Check if user has any of the specified role names"""
        user_role_names = [role.name.lower() for role in member.roles]
        return any(role_name.lower() in user_role_names for role_name in role_names)

    async def _is_trusted_user(self, member: discord.Member) -> bool:
        """Enhanced trusted user detection (timezone-safe)"""
        criteria = self.config.get("trusted_user_criteria", {})

        # Premium members
        if criteria.get("premium_members", True) and getattr(member, "premium_since", None):
            return True

        now_utc = datetime.now(UTC)

        # Account age check (member.created_at is aware)
        min_account_age = criteria.get("account_age_days", 30)
        try:
            account_age_days = (now_utc - member.created_at).days
        except Exception:
            # If unavailable, fail closed (not trusted)
            return False
        if account_age_days < min_account_age:
            return False

        # Server join age check (member.joined_at can be None or aware)
        if getattr(member, "joined_at", None):
            try:
                min_join_age = criteria.get("server_join_age_hours", 24)
                join_age_hours = (now_utc - member.joined_at).total_seconds() / 3600.0
                if join_age_hours < min_join_age:
                    return False
            except Exception:
                # If subtraction fails, treat as not trusted
                return False

        # Warning count check (restart-surviving: includes user_warning_state)
        if criteria.get("no_warnings_required", True):
            max_warnings = criteria.get("warns_max_for_trust", 0)
            await self._ensure_warn_state(member.id)
            if self.warning_count(member.id) > max_warnings:
                return False

        # Phone verification (not available via discord.py; skip)
        # Trusted role names
        trusted_roles = criteria.get("trusted_role_names", [])
        if trusted_roles and await self._has_role_name(member, trusted_roles):
            return True

        # If account is old enough and meets criteria
        return account_age_days >= min_account_age

    # Additional handlers for specific violations
    async def _handle_raid_detection(self, guild: discord.Guild):
        """Handle detected raid"""
        anti_raid = self.config.get("anti_raid", {})

        # Auto slowmode
        slowmode_seconds = anti_raid.get("auto_slowmode_seconds", 10)

        # Apply to general channels
        channels_affected = 0
        for channel in guild.text_channels:
            if channel.permissions_for(guild.me).manage_channels:
                try:
                    await channel.edit(slowmode_delay=slowmode_seconds)
                    channels_affected += 1
                except discord.Forbidden:
                    pass

        # Log raid detection
        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Anti-Raid System",
                title="🚨 Raid Detected",
                description="Burst join threshold exceeded - automatic countermeasures activated",
                level=LogLevel.CRITICAL,
                fields={
                    "Join Count": str(len(self.user_join_times)),
                    "Time Window": f"{anti_raid.get('burst_window_seconds', 30)}s",
                    "Action Taken": f"Auto-slowmode enabled ({slowmode_seconds}s)",
                    "Channels Affected": str(channels_affected),
                    "Server": guild.name,
                    "Recommendation": "Monitor for suspicious activity and consider manual intervention",
                },
            )

    async def _handle_new_account(self, member: discord.Member, account_age_hours: float):
        """Handle new account detection"""
        # Less than 1 hour old
        # Consider auto-kick or flag for manual review
        if account_age_hours < 1 and self.embed_logger:
            await self.embed_logger.log_custom(
                service="New Account Monitor",
                title="⚠️ Very New Account Joined",
                description="Extremely new account detected - potential risk",
                level=LogLevel.WARNING,
                fields={
                    "User": f"{member.mention} ({member.id})",
                    "Account Age": f"{account_age_hours:.1f} hours",
                    "Username": member.name,
                    "Suggested Action": "Monitor closely or consider manual verification",
                    "Risk Level": "🔴 High" if account_age_hours < 0.5 else "🟡 Medium",
                },
            )

    async def _handle_message_spam(self, message: discord.Message):
        """Handle message rate limit violation.

        The dry-run gate was missing here. `MOD_DRY_RUN` defaults to ``True`` and
        `/modconfig` reports `dry_run_effective=True`, but this path (by far the
        most frequently triggered) deleted messages and handed out real
        five-minute mutes. So shadow mode never applied to the rate limit and the
        reported state did not match what the bot was doing.
        """
        if self._is_dry_run():
            logger.info(
                "[Moderation] DRY-RUN message-spam: author=%s channel=%s",
                message.author.id,
                getattr(message.channel, "name", "?"),
            )
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Smart Moderation",
                    title="Message Spam (dry-run)",
                    description=f"<@{message.author.id}> překročil limit zpráv — netrestáno",
                    level=LogLevel.INFO,
                    fields={
                        "User": f"<@{message.author.id}>",
                        "Channel": getattr(message.channel, "mention", "?"),
                    },
                )
            return

        with contextlib.suppress(Exception):
            await message.delete()

        # Timeout for spam
        try:
            await message.author.timeout(
                datetime.now(UTC) + timedelta(minutes=5),
                reason="Message spam - rate limit exceeded",
            )
            from .shame_service import record_action

            await record_action(
                self.bot,
                user=message.author,
                kind="timeout",
                reason="Spam zprávami (překročen limit)",
                channel_id=getattr(message.channel, "id", None),
                rule="Automatická moderace: spam zprávami",
                action_label="Timeout 5 min",
            )

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Smart Moderation",
                    title="Message Spam Detected",
                    description=f"<@{message.author.id}> exceeded message rate limits",
                    level=LogLevel.WARNING,
                    fields={
                        "User": f"<@{message.author.id}>",
                        "Violation": "Message rate limit exceeded",
                        "Action": "5-minute timeout",
                        "Channel": message.channel.mention,
                    },
                )
        except discord.Forbidden:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Smart Moderation",
                    error=Exception("Cannot timeout spam user - insufficient permissions"),
                    context=f"Message spam by {message.author.id}",
                )

        with contextlib.suppress(Exception):
            await message.channel.send(
                f"{message.author.mention} slow down! You're sending messages too quickly.",
                delete_after=10,
            )

    async def _handle_duplicate_spam(self, message: discord.Message):
        """Handle duplicate message spam"""
        with contextlib.suppress(Exception):
            await message.delete()

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Smart Moderation",
                title="Duplicate Spam Detected",
                description=f"<@{message.author.id}> sent duplicate messages",
                level=LogLevel.INFO,
                fields={
                    "User": f"<@{message.author.id}>",
                    "Violation": "Duplicate message spam",
                    "Action": "Message deleted",
                    "Channel": message.channel.mention,
                },
            )

        with contextlib.suppress(Exception):
            await message.channel.send(
                f"{message.author.mention} please don't repeat the same message.", delete_after=15
            )

    async def _handle_cross_channel_spam(self, message: discord.Message):
        """
        Handle the same message blasted across multiple channels at once.

        Treated as a strong spam signal: records a warning and applies the
        MUTE-FIRST escalating timeout via the central _execute_action gate
        (so dry-run and human-in-loop invariants are respected). The spam flag
        makes the escalation start higher on the ladder than a normal medium
        offence.
        """
        user_id = str(message.author.id)
        warning = {
            "timestamp": datetime.now(UTC),
            "violations": ["cross_channel_spam", "repetitive_content"],
            "severity": "medium",
            "suspicion_score": 30,
            "ai_reason": "Cross-channel spam: identical message in multiple channels",
            "source": "rule",
            "message_content": (message.content or "")[:200],
            "channel": getattr(message.channel, "name", "?"),
            "message_id": message.id,
        }
        warning_count = await self._record_warning(user_id, warning)
        action = self._determine_action(
            "medium",
            warning_count,
            warning["violations"],
            is_spam=True,
        )
        logger.info(
            "[Moderation] cross-channel-spam: author=%s action=%s",
            message.author.id,
            action,
        )
        await self._execute_action(message, action, warning)
        if self.embed_logger:
            await self._log_moderation_incident(message, warning, action)

    async def _handle_reaction_spam(self, user: discord.User, channel: discord.TextChannel):
        """Handle reaction spam.

        This was the only path in the whole service that punished without
        exemptions and regardless of dry-run: `on_reaction_add` only checked
        `user.bot` and muted straight away. An admin or moderator reacting to 25
        messages a minute during a vote (which is common) got a two-minute
        timeout, despite being exempt from every other part of the pipeline.
        And with `/dryrun` on, the punishment was real.
        """
        try:
            member = channel.guild.get_member(user.id)
            if not member:
                return

            # Same exemptions as for messages (`_should_moderate_message`):
            # Discord admins, whitelisted roles, trusted users.
            perms = getattr(member, "guild_permissions", None)
            if (
                (perms and perms.administrator)
                or await self._has_whitelisted_role(member)
                or await self._is_trusted_user(member)
            ):
                logger.debug("[Moderation] reaction-spam skip (exempt): user=%s", member.id)
                return

            if self._is_dry_run():
                logger.info(
                    "[Moderation] DRY-RUN reaction-spam: user=%s by=%s",
                    member.id,
                    getattr(channel, "name", "?"),
                )
                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="Smart Moderation",
                        title="Reaction Spam (dry-run)",
                        description=f"<@{user.id}> překročil limit reakcí — netrestáno (dry-run)",
                        level=LogLevel.INFO,
                        fields={"User": f"<@{user.id}>", "Channel": channel.mention},
                    )
                return

            await member.timeout(datetime.now(UTC) + timedelta(minutes=2), reason="Reaction spam")
            from .shame_service import record_action

            await record_action(
                self.bot,
                user=member,
                kind="timeout",
                reason="Spam reakcemi (překročen limit)",
                channel_id=getattr(channel, "id", None),
                rule="Automatická moderace: spam reakcemi",
                action_label="Timeout 2 min",
            )
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Smart Moderation",
                    title="Reaction Spam Detected",
                    description=f"<@{user.id}> exceeded reaction rate limits",
                    level=LogLevel.WARNING,
                    fields={
                        "User": f"<@{user.id}>",
                        "Violation": "Reaction rate limit exceeded",
                        "Action": "2-minute timeout",
                        "Channel": channel.mention,
                    },
                )
        except discord.Forbidden:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Smart Moderation",
                    error=Exception("Cannot timeout reaction spammer - insufficient permissions"),
                    context=f"Reaction spam by {user.id}",
                )

    # ----------------------------------------------------------------- #
    # moderation_queue — shared review queue (contract section 2)
    # ----------------------------------------------------------------- #

    @staticmethod
    def _pool():
        """Current asyncpg pool or None. Imported lazily (circular imports)."""
        try:
            from ..database.database_service import database_service
        except Exception:
            return None
        return getattr(database_service, "pool", None)

    async def _bootstrap_moderation_queue(self) -> None:
        """
        Startup housekeeping for the shared queue:
          * pending rows older than 48 h become ``expired``;
          * the remaining pending rows are loaded back into ``review_queue`` so
            /modqueue and the in-memory pruning keep working after a restart.
        """
        pool = self._pool()
        if pool is None:
            return
        expired = await ModerationQueueQueries.expire_stale_pending(pool, hours=QUEUE_EXPIRY_HOURS)
        rows = await ModerationQueueQueries.load_pending(pool)
        restored = 0
        now = datetime.now(UTC)
        known = {item.get("db_id") for item in self.review_queue}
        for row in rows:
            if row["id"] in known:
                continue
            if is_stale_pending(row.get("created_at"), now, hours=QUEUE_EXPIRY_HOURS):
                continue  # should already be 'expired'; never resurrect it
            self.review_queue.append(
                {
                    "db_id": int(row["id"]),
                    "message_id": int(row["message_id"]) if row["message_id"] else None,
                    "channel_id": int(row["channel_id"]),
                    "author_id": int(row["user_id"]),
                    "content": row["content"] or "",
                    "violations": [
                        v.strip() for v in str(row["reason"] or "").split(",") if v.strip()
                    ],
                    "suspicion_score": 0,
                    "timestamp": row["created_at"],
                    "status": "pending",
                }
            )
            restored += 1
        logger.info(
            "[Moderation] moderation_queue bootstrap: %d expired, %d pending restored",
            expired,
            restored,
        )

    async def _moderation_queue_loop(self) -> None:
        """
        Every ~15 s: carry out decisions that are recorded but not yet executed.

        Picks up rows decided by the WEB as well as by Discord buttons (the
        buttons execute immediately and this loop is their safety net). Any
        failure sets ``error`` AND ``executed_at`` so a row can never be retried
        forever. The loop itself never dies: every iteration is wrapped.
        """
        while True:
            try:
                await asyncio.sleep(QUEUE_LOOP_INTERVAL_S)
                await self.process_queue_decisions()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[Moderation] queue loop iteration failed (ignored): %s", e)

    async def process_queue_decisions(self, *, limit: int = 25) -> int:
        """Execute every pending decision once. Returns how many were handled."""
        pool = self._pool()
        if pool is None:
            return 0
        rows = await ModerationQueueQueries.fetch_executable(pool, limit=limit)
        handled = 0
        for row in rows:
            row_id = int(row["id"])
            if row_id in self._executing:
                # A Discord button is mid-flight on this row (it decided and is
                # executing right now, before executed_at is written). Skipping
                # avoids deleting the same message twice.
                continue
            error: str | None = None
            self._executing.add(row_id)
            try:
                try:
                    await self._execute_queue_decision(row)
                except Exception as e:
                    error = f"{type(e).__name__}: {e}"
                    logger.warning("[Moderation] queue item %s execution failed: %s", row_id, error)
                try:
                    await ModerationQueueQueries.mark_executed(pool, row_id, error=error)
                except Exception as e:
                    # Could not close the row out — leave it, the next pass
                    # retries. (Bounded: only reachable while the DB is broken.)
                    logger.warning("[Moderation] cannot mark queue item executed: %s", e)
                    continue
            finally:
                self._executing.discard(row_id)
            self._mark_local_review_item(row_id, row.get("status", "?"))
            handled += 1
        return handled

    async def _execute_queue_decision(self, row: dict) -> None:
        """
        Carry out one decision.

        ``approved`` -> the flagged message is removed (the intervention was
        confirmed). ``rejected`` -> false positive, nothing happens at all.

        Dry-run is honoured exactly like every other punitive path: nothing
        destructive happens, only a log line. Deliberately conservative: an
        approval deletes the message and records the warning, it never bans or
        kicks autonomously — those stay human-in-the-loop on Discord.
        """
        status = str(row.get("status") or "").lower()
        if status != "approved":
            logger.info(
                "[Moderation] queue item %s rejected (%s) — no action",
                row.get("id"),
                row.get("decided_source"),
            )
            return

        if self._is_dry_run():
            logger.info(
                "[Moderation][DRY-RUN] queue item %s approved by %s — would delete message %s",
                row.get("id"),
                row.get("decided_source"),
                row.get("message_id"),
            )
            return

        message_id = row.get("message_id")
        channel_id = row.get("channel_id")
        if not message_id or not channel_id or self.bot is None:
            return

        channel = self.bot.get_channel(int(channel_id))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(channel_id))
            except discord.NotFound:
                return  # channel is gone — nothing left to moderate
        try:
            msg = await channel.fetch_message(int(message_id))
        except discord.NotFound:
            return  # already deleted — the decision is satisfied
        await msg.delete()
        logger.info(
            "[Moderation] queue item %s approved by %s (%s) — message %s deleted",
            row.get("id"),
            row.get("decided_source"),
            row.get("decided_by"),
            message_id,
        )
        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Manual Review",
                title="Rozhodnutí fronty provedeno",
                description=f"Zásah schválen — zpráva <@{row.get('user_id')}> smazána.",
                level=LogLevel.WARNING,
                fields={
                    "Fronta ID": str(row.get("id")),
                    "Rozhodl": f"<@{row.get('decided_by')}>" if row.get("decided_by") else "—",
                    "Zdroj": str(row.get("decided_source") or "—"),
                    "Důvod": str(row.get("reason") or "—")[:200],
                },
            )

    def _mark_local_review_item(self, db_id: int, status: str) -> None:
        """Keep the in-memory mirror of the queue in sync (pure bookkeeping)."""
        for item in self.review_queue:
            if item.get("db_id") == db_id:
                item["status"] = status
                item["reviewed_at"] = datetime.now(UTC)
                return

    async def decide_queue_item(
        self,
        db_id: int,
        *,
        status: str,
        decided_by: int | None,
        decided_source: str = "discord",
    ) -> bool:
        """
        Record a decision and execute it right away (used by the Discord
        buttons). Returns False when the row was already decided by somebody
        else — the ``WHERE status='pending'`` guard makes this race-safe.
        """
        pool = self._pool()
        if pool is None:
            return False
        row = await ModerationQueueQueries.decide(
            pool,
            db_id,
            status=status,
            decided_by=decided_by,
            decided_source=decided_source,
        )
        if row is None:
            return False
        error: str | None = None
        # Claim the row so the 15 s loop does not execute it a second time in
        # the window between the decision and executed_at being written.
        self._executing.add(int(db_id))
        try:
            try:
                await self._execute_queue_decision(row)
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                logger.warning("[Moderation] queue item %s execution failed: %s", db_id, error)
            try:
                await ModerationQueueQueries.mark_executed(pool, db_id, error=error)
            except Exception as e:
                logger.warning("[Moderation] cannot mark queue item executed: %s", e)
        finally:
            self._executing.discard(int(db_id))
        self._mark_local_review_item(db_id, status)
        return True

    async def _queue_for_manual_review(
        self, message: discord.Message, violations: list[str], score: int
    ):
        """Queue message for manual review (in memory + shared `moderation_queue`)."""
        review_item = {
            "message_id": message.id,
            "channel_id": message.channel.id,
            "author_id": message.author.id,
            "content": message.content[:500],
            "violations": violations,
            "suspicion_score": score,
            "timestamp": datetime.now(UTC),
            "status": "pending",
            "db_id": None,
        }

        self.review_queue.append(review_item)

        # Persist so the web can see and decide. A DB outage only costs the
        # web-side visibility — the in-memory queue and the Discord log stay.
        try:
            review_item["db_id"] = await ModerationQueueQueries.enqueue(
                self._pool(),
                message_id=message.id,
                channel_id=message.channel.id,
                user_id=message.author.id,
                content=(message.content or "")[:4000],
                reason=", ".join(violations[:8]) or "manual_review",
                severity=severity_from_score(score, violations),
                ai_meta={
                    "suspicion_score": score,
                    "violations": violations,
                    "channel": getattr(message.channel, "name", "?"),
                },
            )
        except Exception as e:
            logger.warning("[Moderation] moderation_queue INSERT failed (memory only): %s", e)

        if review_item["db_id"]:
            await self._post_review_buttons(message, review_item, violations, score)

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Manual Review Queue",
                title="Message Queued for Review",
                description="High suspicion content requires manual review",
                level=LogLevel.WARNING,
                fields={
                    "User": f"<@{message.author.id}>",
                    "Suspicion Score": str(score),
                    "Violations": ", ".join(violations),
                    "Queue Size": str(len(self.review_queue)),
                    "Channel": message.channel.mention,
                    "Action Required": "Manual moderator review needed",
                },
            )

    async def _post_review_buttons(
        self,
        message: discord.Message,
        review_item: dict,
        violations: list[str],
        score: int,
    ) -> None:
        """
        Offer the same decision on Discord that the web offers in its UI.

        Pressing a button writes ``decided_source='discord'`` through exactly the
        same code path the web uses, so the two can never disagree — whoever
        gets there first wins the optimistic lock.
        """
        channel = await self._get_mod_log_channel()
        if channel is None:
            return
        body = (
            f"🕵️ **Ke kontrole #{review_item['db_id']}** — <@{message.author.id}> "
            f"v {getattr(message.channel, 'mention', '?')}\n"
            f"Důvod: {', '.join(violations[:5]) or 'n/a'} (score {score})\n"
            f"> {self._escape_log_content(message.content or '', 300)}"
        )
        try:
            await channel.send(
                body, view=_ReviewDecisionView(self, int(review_item["db_id"]), message.author.id)
            )
        except Exception as e:
            logger.warning("[Moderation] cannot post review buttons: %s", e)

    async def _cleanup_old_data(self):
        """Periodic cleanup of old tracking data"""
        while True:
            try:
                await asyncio.sleep(3600)  # Every hour
                await self._cleanup_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # Never let the housekeeping task die — it also drives the
                # warning decay that keeps escalation honest.
                logger.warning("[Moderation] cleanup iteration failed (ignored): %s", e)

    async def _cleanup_once(self):
        """One housekeeping pass (extracted so the loop can guard it)."""
        current_time = time.time()
        cleaned_items = 0

        # Clean old rate limit data
        for user_id in list(self.user_rate_limits.keys()):
            while (
                self.user_rate_limits[user_id]
                and current_time - self.user_rate_limits[user_id][0] > 600
            ):  # 10 minutes
                self.user_rate_limits[user_id].popleft()
                cleaned_items += 1

            if not self.user_rate_limits[user_id]:
                del self.user_rate_limits[user_id]

        # Clean old reaction data
        for user_id in list(self.user_reaction_limits.keys()):
            while (
                self.user_reaction_limits[user_id]
                and current_time - self.user_reaction_limits[user_id][0] > 3600
            ):  # 1 hour
                self.user_reaction_limits[user_id].popleft()
                cleaned_items += 1

            if not self.user_reaction_limits[user_id]:
                del self.user_reaction_limits[user_id]

        # Spam-detection history only matters for minutes; drop idle users so
        # the dicts don't grow with every member who ever wrote a message.
        for user_id in list(self.user_message_history.keys()):
            history = self.user_message_history[user_id]
            if not history or current_time - history[-1]["timestamp"] > 600:
                del self.user_message_history[user_id]
        for user_id in list(self.user_cross_channel.keys()):
            events = self.user_cross_channel[user_id]
            if not events or current_time - events[-1][2] > 600:
                del self.user_cross_channel[user_id]

        # Clean old warnings (keep for configured duration)
        retention_days = self.config.get("logging", {}).get("store_user_history_days", 90)
        cutoff_time = datetime.now(UTC) - timedelta(days=retention_days)

        for user_id in list(self.user_warnings.keys()):
            old_count = len(self.user_warnings[user_id])
            self.user_warnings[user_id] = [
                warning
                for warning in self.user_warnings[user_id]
                if warning["timestamp"] > cutoff_time
            ]
            cleaned_items += old_count - len(self.user_warnings[user_id])

            if not self.user_warnings[user_id]:
                del self.user_warnings[user_id]

        # Same decay rule applied to the RESTORED counters (contract section 4:
        # "existing decay rules stay, only the state survives a restart").
        cleaned_items += self._decay_persisted_warnings(cutoff_time)
        try:
            await UserWarningStateQueries.purge_older_than(self._pool(), days=retention_days)
        except Exception as e:
            logger.warning("[Moderation] user_warning_state purge failed (non-fatal): %s", e)

        # Prune the manual review queue (it holds full message content).
        cleaned_items += self._prune_review_queue(cutoff_time)

        if cleaned_items > 0 and self.embed_logger:
            await self.embed_logger.log_custom(
                service="Smart Moderation",
                title="Data Cleanup Completed",
                description="Periodic cleanup of old moderation data",
                level=LogLevel.INFO,
                fields={
                    "Items Cleaned": str(cleaned_items),
                    "Retention Period": f"{retention_days} days",
                    "Active Users Tracked": str(len(self.user_warnings)),
                    "Rate Limit Entries": str(len(self.user_rate_limits)),
                },
            )

    # ----------------------------------------------------------------- #
    # user_warning_state — escalation counters that survive a restart
    # (contract section 4)
    # ----------------------------------------------------------------- #

    def _decay_persisted_warnings(self, cutoff_time: datetime) -> int:
        """
        Drop restored counters whose last warning is older than the retention
        cutoff. Mirror of the in-memory decay above; pure (no I/O), so the rule
        can be unit-tested. Returns how many users were forgotten.
        """
        removed = 0
        for user_id in list(self._persisted_warn.keys()):
            last_at = self._persisted_warn_last_at.get(user_id)
            if last_at is None or last_at <= cutoff_time:
                self._persisted_warn.pop(user_id, None)
                self._persisted_warn_last_at.pop(user_id, None)
                # Force a re-read if the user shows up again — the DB row may
                # still hold a fresher value than we remember.
                self._warn_state_loaded.discard(user_id)
                removed += 1
        return removed

    def warning_count(self, user_id: str | int) -> int:
        """
        Effective escalation counter: warnings recorded in this process PLUS the
        count restored from ``user_warning_state``. Synchronous — uses only what
        is already cached.
        """
        uid = str(user_id)
        return len(self.user_warnings.get(uid, [])) + self._persisted_warn.get(uid, 0)

    async def _ensure_warn_state(self, user_id: str | int) -> None:
        """
        Load a user's persisted counter once per process (lazy, on first use).

        Never raises and never blocks the message pipeline for long: after a DB
        failure we back off for WARN_STATE_RETRY_COOLDOWN_S and behave exactly
        like the old in-memory-only implementation.
        """
        uid = str(user_id)
        if uid in self._warn_state_loaded:
            return
        if time.monotonic() < self._warn_state_retry_after:
            return
        pool = self._pool()
        if pool is None:
            self._warn_state_retry_after = time.monotonic() + WARN_STATE_RETRY_COOLDOWN_S
            return
        try:
            row = await UserWarningStateQueries.get(pool, int(uid))
        except Exception as e:
            self._warn_state_retry_after = time.monotonic() + WARN_STATE_RETRY_COOLDOWN_S
            logger.warning("[Moderation] warning-state read failed for %s: %s", uid, e)
            return
        self._warn_state_loaded.add(uid)
        if not row:
            return
        retention_days = self.config.get("logging", {}).get("store_user_history_days", 90)
        cutoff = datetime.now(UTC) - timedelta(days=retention_days)
        last_at = row.get("last_at")
        if last_at is None or last_at <= cutoff:
            return  # decayed — treat as zero, the hourly purge removes the row
        self._persisted_warn[uid] = max(0, int(row.get("count") or 0))
        self._persisted_warn_last_at[uid] = last_at

    async def _record_warning(self, user_id: str | int, warning: dict) -> int:
        """
        Append a warning in memory and persist the resulting counter.

        Returns the effective warning count used for escalation. The DB write is
        best-effort: if it fails, escalation still works for this process, it
        just will not survive a restart.
        """
        uid = str(user_id)
        await self._ensure_warn_state(uid)
        self.user_warnings.setdefault(uid, []).append(warning)
        count = self.warning_count(uid)
        last_at = warning.get("timestamp") or datetime.now(UTC)
        self._persisted_warn_last_at[uid] = last_at
        try:
            await UserWarningStateQueries.upsert(
                self._pool(), int(uid), count=count, last_at=last_at
            )
        except Exception as e:
            logger.warning("[Moderation] warning-state write failed for %s: %s", uid, e)
        return count

    def _prune_review_queue(self, cutoff_time: datetime) -> int:
        """Prune the in-memory manual review queue.

        Drops already-processed (non-pending) items older than ``cutoff_time``
        and hard-caps the total size (newest entries kept) so the queue — which
        stores message content — cannot grow unboundedly over a long uptime.
        Returns the number of removed items.
        """
        before = len(self.review_queue)
        self.review_queue = [
            item
            for item in self.review_queue
            if item["status"] == "pending" or item["timestamp"] > cutoff_time
        ]
        max_queue = self.config.get("review_queues", {}).get("max_size", 500)
        if len(self.review_queue) > max_queue:
            self.review_queue = self.review_queue[-max_queue:]
        return before - len(self.review_queue)

    # Management methods
    def get_moderation_stats(self) -> dict:
        """Get comprehensive moderation statistics"""
        self._check_ai_daily_rollover()
        total_warnings = sum(len(warnings) for warnings in self.user_warnings.values())
        active_users_tracked = len(
            [
                uid
                for uid, warnings in self.user_warnings.items()
                if warnings and warnings[-1]["timestamp"] > datetime.now(UTC) - timedelta(days=7)
            ]
        )

        return {
            "enabled": self.config.get("enabled", False),
            "version": self.config.get("version", "unknown"),
            "ai_calls_today": self.ai_calls_today,
            "daily_limit": self.config.get("limits", {}).get("daily_ai_limit", 500),
            "total_users_warned": len(self.user_warnings),
            "restored_users_warned": len(self._persisted_warn),
            "total_warnings_issued": total_warnings + sum(self._persisted_warn.values()),
            "active_users_tracked": active_users_tracked,
            "review_queue_size": len(self.review_queue),
            "bad_word_categories": len(self.config.get("bad_words", {})),
            "compiled_patterns": len(self.compiled_regex),
            "anti_raid_enabled": self.config.get("anti_raid", {}).get("enabled", False),
            "whitelisted_channels": len(self.config.get("whitelisted_channels", [])),
            "whitelisted_roles": len(self.config.get("whitelisted_roles", [])),
        }

    def _check_ai_daily_rollover(self):
        """Lazily reset the AI-call counter when the calendar day changes.

        Called from the budget guard / stats instead of a background task so a
        day that exhausts ``daily_ai_limit`` can never leave AI moderation
        silently disabled for the rest of the (weeks-long) process lifetime.
        """
        today = date.today()
        if today != self._ai_calls_date:
            old_count = self.ai_calls_today
            self._ai_calls_date = today
            self.ai_calls_today = 0
            if old_count:
                logger.info(
                    "Daily AI usage counter auto-reset on date rollover (was %s)", old_count
                )

    def reset_daily_limits(self):
        """Reset daily counters"""
        old_count = self.ai_calls_today
        self.ai_calls_today = 0
        self._ai_calls_date = date.today()

        if self.embed_logger:
            spawn(
                self.embed_logger.log_custom(
                    service="Smart Moderation",
                    title="Daily Limits Reset",
                    description="AI usage counters have been reset",
                    level=LogLevel.INFO,
                    fields={
                        "Previous AI Calls": str(old_count),
                        "New AI Calls": "0",
                        "Daily Limit": str(
                            self.config.get("limits", {}).get("daily_ai_limit", 500)
                        ),
                        "Reset By": "Manual admin action",
                    },
                )
            )

        logger.info("Daily AI usage limits reset")

    def apply_effective_config(self, config: dict) -> None:
        """
        Swap in the effective configuration computed by
        :class:`bot.services.bot_config_service.BotConfigService`
        (moderation.json defaults + the web's ``bot_config`` overlay).

        Synchronous and cheap: replace the dict, recompile the regexes. Called
        at startup and again whenever the overlay changes (~60 s poll), so a
        setting can be changed from the web WITHOUT restarting the bot. Raising
        here is caught by the caller and simply leaves the previous config
        active.
        """
        if not isinstance(config, dict) or not config:
            raise ValueError("effective config must be a non-empty dict")
        old_version = self.config.get("version", "unknown")
        self.config = config
        self._compile_regex_patterns()
        logger.info(
            "[Moderation] effective config applied (v%s -> v%s, %d pattern groups)",
            old_version,
            self.config.get("version", "unknown"),
            len(self.compiled_regex),
        )

    async def stop(self) -> None:
        """Cancel background loops (graceful shutdown / tests)."""
        for task in (self._queue_task, self._cleanup_task):
            if task:
                task.cancel()
        self._queue_task = None
        self._cleanup_task = None

    async def reload_configuration(self):
        """Reload configuration and recompile patterns"""
        old_version = self.config.get("version", "unknown")
        old_enabled = self.config.get("enabled", False)

        self._load_configuration()
        self._compile_regex_patterns()

        # Re-apply the web overlay on top of the freshly read file. Without this
        # /modreload would silently throw away every bot_config change until
        # somebody edited the config on the web again.
        try:
            from .bot_config_service import get_config_service

            cfg_service = get_config_service()
            if cfg_service is not None:
                # set_base_defaults (not a plain assignment): sections other
                # cogs registered — e.g. ``economy`` — must survive the reload.
                cfg_service.set_base_defaults(copy.deepcopy(self.config))
                await cfg_service.reload(force=True)
        except Exception as e:
            logger.warning("[Moderation] overlay re-apply after reload failed: %s", e)

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Smart Moderation",
                title="Configuration Reloaded",
                description="Moderation configuration has been reloaded from file",
                level=LogLevel.SUCCESS,
                fields={
                    "Previous Version": str(old_version),
                    "New Version": str(self.config.get("version", "unknown")),
                    "Previous Status": "Enabled" if old_enabled else "Disabled",
                    "New Status": "Enabled" if self.config.get("enabled", False) else "Disabled",
                    "Patterns Compiled": str(len(self.compiled_regex)),
                    "Bad Word Categories": str(len(self.config.get("bad_words", {}))),
                },
            )

        logger.info("Moderation configuration reloaded")

    async def get_user_warnings(self, user_id: str) -> list[dict]:
        """Get warnings for a specific user"""
        return self.user_warnings.get(user_id, [])

    async def clear_user_warnings(self, user_id: str):
        """Clear warnings for a user (memory + persisted counter)."""
        uid = str(user_id)
        warning_count = self.warning_count(uid)
        had_state = uid in self.user_warnings or uid in self._persisted_warn
        self.user_warnings.pop(uid, None)
        self._persisted_warn.pop(uid, None)
        self._persisted_warn_last_at.pop(uid, None)
        self._warn_state_loaded.add(uid)
        try:
            await UserWarningStateQueries.clear(self._pool(), int(uid))
        except Exception as e:
            logger.warning("[Moderation] warning-state clear failed for %s: %s", uid, e)

        if had_state and self.embed_logger:
            await self.embed_logger.log_custom(
                service="Smart Moderation",
                title="User Warnings Cleared",
                description="All warnings cleared for user",
                level=LogLevel.INFO,
                fields={
                    "User": f"<@{user_id}>",
                    "Warnings Cleared": str(warning_count),
                    "Action": "Manual admin action",
                },
            )

    def get_review_queue(self) -> list[dict]:
        """Get pending review items"""
        return [item for item in self.review_queue if item["status"] == "pending"]

    async def process_review_item(self, item_id: int, action: str, moderator_id: str):
        """Process a review queue item"""
        if 0 <= item_id < len(self.review_queue):
            self.review_queue[item_id]["status"] = action
            self.review_queue[item_id]["reviewed_by"] = moderator_id
            self.review_queue[item_id]["reviewed_at"] = datetime.now(UTC)

            # Mirror the decision into the shared queue when the item is backed
            # by a row (so the web sees the same outcome). Best effort.
            db_id = self.review_queue[item_id].get("db_id")
            if db_id and action in ("approved", "rejected"):
                try:
                    await self.decide_queue_item(
                        int(db_id),
                        status=action,
                        decided_by=int(moderator_id) if moderator_id else None,
                        decided_source="discord",
                    )
                except Exception as e:
                    logger.warning("[Moderation] review decision not persisted: %s", e)

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="Manual Review",
                    title="Review Item Processed",
                    description="Review queue item processed by moderator",
                    level=LogLevel.INFO,
                    fields={
                        "Moderator": f"<@{moderator_id}>",
                        "Action": action,
                        "Original Score": str(self.review_queue[item_id]["suspicion_score"]),
                        "Original Author": f"<@{self.review_queue[item_id]['author_id']}>",
                        "Item ID": str(item_id),
                    },
                )


class _ReviewDecisionView(discord.ui.View):
    """
    Approve / reject buttons for one ``moderation_queue`` row.

    Both buttons go through ``SmartModerationService.decide_queue_item``, i.e.
    exactly the same UPDATE the web performs, with ``decided_source='discord'``.
    The ``WHERE status='pending'`` guard means a row already decided on the web
    simply reports "už rozhodnuto" instead of being executed twice.

    Note: this view is not persistent across restarts (discord.py would need a
    registered custom_id view). After a restart the row is still decidable from
    the web, and the 15 s loop executes it — the buttons are a convenience, not
    the contract.
    """

    def __init__(self, service, db_id: int, target_id: int, timeout: float = 86400):
        super().__init__(timeout=timeout)
        self.service = service
        self.db_id = int(db_id)
        self.target_id = int(target_id)

    async def _decide(self, interaction: discord.Interaction, status: str, label: str):
        perms = getattr(interaction.user, "guild_permissions", None)
        if not perms or not (perms.manage_messages or perms.ban_members):
            await interaction.response.send_message(
                "Nemáš oprávnění rozhodovat o moderační frontě.", ephemeral=True
            )
            return
        try:
            ok = await self.service.decide_queue_item(
                self.db_id,
                status=status,
                decided_by=interaction.user.id,
                decided_source="discord",
            )
        except Exception as e:
            await interaction.response.edit_message(
                content=f"❌ Rozhodnutí selhalo: {e}", view=None
            )
            return
        if not ok:
            await interaction.response.edit_message(
                content=f"⏭️ Položka #{self.db_id} už byla rozhodnuta jinde (web / jiný mod).",
                view=None,
            )
            return
        await interaction.response.edit_message(
            content=(
                f"{label} — položka #{self.db_id} pro <@{self.target_id}> "
                f"(rozhodl <@{interaction.user.id}>)."
            ),
            view=None,
        )

    @discord.ui.button(label="Smazat (potvrdit zásah)", style=discord.ButtonStyle.danger)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, "approved", "✅ Zásah potvrzen")

    @discord.ui.button(label="Nechat (falešný poplach)", style=discord.ButtonStyle.secondary)
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, "rejected", "🚫 Falešný poplach")


class _StaffActionView(discord.ui.View):
    """
    Human-in-the-loop confirmation for ban/kick.

    A staff member must press Confirm before any ban/kick is executed; Dismiss
    cancels it. The bot NEVER bans/kicks autonomously (only via this view, and
    never in dry-run mode).
    """

    def __init__(
        self, service, target: discord.abc.User, kind: str, warning: dict, timeout: float = 86400
    ):
        super().__init__(timeout=timeout)
        self.service = service
        self.target = target
        self.kind = kind  # "ban" | "kick"
        self.warning = warning

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.ban_members:
            await interaction.response.send_message(
                "Nemáš oprávnění potvrdit tuto akci.", ephemeral=True
            )
            return

        reason = f"Auto-moderation (staff-confirmed by {interaction.user.id}): " + ", ".join(
            self.warning.get("violations", [])[:5]
        )
        guild = interaction.guild
        member = guild.get_member(self.target.id) if guild else None
        try:
            done = False
            if self.kind == "ban":
                await guild.ban(self.target, reason=reason, delete_message_days=1)
                done = True
            elif self.kind == "kick" and member:
                await member.kick(reason=reason)
                done = True
            if done:
                from .shame_service import record_action

                violations = ", ".join(self.warning.get("violations", [])[:5])
                await record_action(
                    interaction.client,
                    user=self.target,
                    kind=self.kind,
                    reason=violations,
                    moderator=interaction.user,
                    content=self.warning.get("message_content", "") or "",
                    rule=f"Automatická moderace (potvrzeno): {violations}",
                )
            await interaction.response.edit_message(
                content=f"✅ {self.kind.upper()} provedeno na <@{self.target.id}> (potvrdil <@{interaction.user.id}>).",
                view=None,
            )
        except discord.Forbidden:
            await interaction.response.edit_message(
                content=f"❌ Bot nemá oprávnění provést {self.kind}.", view=None
            )
        except Exception as e:
            await interaction.response.edit_message(content=f"❌ Akce selhala: {e}", view=None)

    @discord.ui.button(label="Dismiss", style=discord.ButtonStyle.secondary)
    async def dismiss(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.ban_members:
            await interaction.response.send_message(
                "Nemáš oprávnění zamítnout tuto akci.", ephemeral=True
            )
            return
        await interaction.response.edit_message(
            content=f"🚫 Akce **{self.kind}** zamítnuta moderátorem <@{interaction.user.id}>.",
            view=None,
        )
