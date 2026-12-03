"""Environment-driven bot configuration.

Every setting is read from an environment variable once, when this module is
imported. Role and channel IDs default to the VŠB-TUO student server; override
them in ``.env`` to run the bot on another server (see ``.env.example``).
"""

import os
from dataclasses import dataclass, field
from pathlib import Path


def _split_csv(name: str, default: str = "") -> list[str]:
    raw = os.getenv(name, default)
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    """Integer env var; unset or blank (``NAME=``) falls back to ``default``."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    """Float env var; unset or blank falls back to ``default``."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


@dataclass
class Config:
    """Snapshot of the process environment, one attribute per setting."""

    # Discord
    bot_token: str = os.getenv("DISCORD_BOT_TOKEN", "")
    guild_id: int = _env_int("DISCORD_GUILD_ID", 631124326522945546)
    command_prefix: str = os.getenv("COMMAND_PREFIX", "!")

    # OAuth2
    oauth_client_id: str = os.getenv("OAUTH_CLIENT_ID", "")
    oauth_client_secret: str = os.getenv("OAUTH_CLIENT_SECRET", "")
    # Optional custom endpoints (fallback to AuthService defaults if empty)
    oauth_base_url: str = os.getenv("OAUTH_BASE_URL", "")  # e.g. https://bot.example.org
    oauth_authorize_url: str = os.getenv("OAUTH_AUTHORIZE_URL", "")
    oauth_token_url: str = os.getenv("OAUTH_TOKEN_URL", "")
    oauth_userinfo_url: str = os.getenv("OAUTH_USERINFO_URL", "")

    # Database (Postgres)
    db_host: str = os.getenv("DB_HOST", "postgres")
    db_port: int = _env_int("DB_PORT", 5432)
    db_name: str = os.getenv("DB_NAME", "vsb_discord")
    db_user: str = os.getenv("DB_USER", "vsb_bot")
    db_password: str = os.getenv("DB_PASSWORD", "")

    # Roles
    student_role_id: int = _env_int("STUDENT_ROLE_ID", 691417700949295114)
    teacher_role_id: int = _env_int("TEACHER_ROLE_ID", 689909803119935665)
    admin_role_id: int = _env_int("ADMIN_ROLE_ID", 689908370018402343)
    erasmus_role_id: int = _env_int("ERASMUS_ROLE_ID", 690947461992284211)
    admin_help_role_id: int = _env_int("ADMIN_HELP_ROLE_ID", 691501757943250966)
    developer_role_id: int = _env_int("DEVELOPER_ROLE_ID", 692150310231212092)
    host_role_id: int = _env_int("HOST_ROLE_ID", 690325052658548756)
    absolvent_role_id: int = _env_int("ABSOLVENT_ROLE_ID", 690325135542190091)
    moderator_role_id: int = _env_int("MODERATOR_ROLE_ID", 0)
    vip_role_id: int = _env_int("VIP_ROLE_ID", 0)
    classes_role_ids: list[int] = field(
        default_factory=lambda: [int(x) for x in _split_csv("CLASSES_ROLE_IDS")]
    )

    # Channels
    welcome_channel_id: int = _env_int("WELCOME_CHANNEL_ID", 1411740046817624184)
    bot_channel_id: int = _env_int("BOT_CHANNEL_ID", 691419856632938556)
    admin_log_channel_id: int = _env_int("ADMIN_LOG_CHANNEL_ID", 0)
    verification_channel_id: int = _env_int("VERIFICATION_CHANNEL_ID", 691407527253901312)
    teachers_accounts_channel_id: int = _env_int("TEACHERS_ACCOUNTS_CHANNEL_ID", 0)
    giveaway_channel_id: int = _env_int("GIVEAWAY_CHANNEL_ID", 0)
    vsb_news_channel_id: int = _env_int("VSB_NEWS_CHANNEL_ID", 0)
    # Public spam-trap channel. Anyone who posts here gets escalated (mute ->
    # kick -> ban); see bot/cogs/honeypot_cog.py. 0 disables the trap entirely.
    honeypot_channel_id: int = _env_int("HONEYPOT_CHANNEL_ID", 1530954116191490098)

    # Health Monitor
    # Without an explicit setting the health panel is OFF: a hard-coded default
    # channel that does not exist on the target server made the health service
    # log an ERROR every minute and drowned out real errors.
    health_channel_id: int = _env_int("HEALTH_CHANNEL_ID", 0)
    health_update_interval_s: int = _env_int("HEALTH_UPDATE_INTERVAL_S", 60)

    # General channel for public welcomes/farewells (poems)
    general_channel_id: int = _env_int("GENERAL_CHANNEL_ID", 0)

    # Help Center forum channel for the auto-answer cog
    help_center_forum_channel_id: int = _env_int("HELP_CENTER_FORUM_CHANNEL_ID", 0)

    # Feature flags / toggles
    legacy_prefixes: list[str] = field(default_factory=lambda: _split_csv("LEGACY_PREFIXES"))
    tester_ids: list[int] = field(
        default_factory=lambda: [int(x) for x in _split_csv("TESTER_IDS")]
    )
    messenger_delete_after: int = _env_int("MESSENGER_DELETE_AFTER", 10)
    channel_clean_delete_after: int = _env_int("CHANNEL_CLEAN_DELETE_AFTER", 120)
    verification_teacher_url_prefix: str = os.getenv("VERIFICATION_TEACHER_URL_PREFIX", "")

    # Apps / feature flags
    app_student_verification_enabled: bool = _env_bool("APP_STUDENT_VERIFICATION_ENABLED", False)
    app_student_scraper_enabled: bool = _env_bool("APP_STUDENT_SCRAPER_ENABLED", False)

    # Moderation safety flags (see smart_moderation_service)
    # DRY-RUN / shadow mode: when True, no punitive action (ban/kick/timeout/delete)
    # is executed — actions are only logged. Default True for safety.
    mod_dry_run: bool = _env_bool("MOD_DRY_RUN", True)
    # AI moderation confidence threshold: punitive AI action only when confidence >= this.
    mod_ai_confidence_threshold: float = _env_float("MOD_AI_CONFIDENCE_THRESHOLD", 0.85)
    # Channel where moderation/dry-run/human-in-the-loop embeds are posted.
    mod_log_channel_id: int = _env_int("MOD_LOG_CHANNEL_ID", 0)

    # AI providers. Inference always requires the durable shared ledger.
    groq_api_key: str = os.getenv("GROQ_API_KEY", "")
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    anthropic_workspace_id: str = os.getenv("ANTHROPIC_WORKSPACE_ID", "")
    anthropic_sonnet_model: str = os.getenv("ANTHROPIC_SONNET_MODEL", "claude-sonnet-5-5")
    anthropic_opus_model: str = os.getenv("ANTHROPIC_OPUS_MODEL", "claude-opus-5-5")
    anthropic_haiku_model: str = os.getenv("ANTHROPIC_HAIKU_MODEL", "claude-haiku-5-5")
    anthropic_timeout_seconds: float = _env_float("ANTHROPIC_TIMEOUT_SECONDS", 20)
    ai_request_deadline_seconds: float = _env_float("AI_REQUEST_DEADLINE_SECONDS", 45)
    ai_monthly_budget_usd: str = os.getenv("AI_MONTHLY_BUDGET_USD", "200")
    anthropic_monthly_budget_usd: str = os.getenv("ANTHROPIC_MONTHLY_BUDGET_USD", "190")
    ai_budget_cycle_day: int = _env_int("AI_BUDGET_CYCLE_DAY", 1)
    ai_daily_user_limit: int = _env_int("AI_DAILY_USER_LIMIT", 30)
    ai_opus_daily_user_limit: int = _env_int("AI_OPUS_DAILY_USER_LIMIT", 5)
    ai_opus_concurrency: int = _env_int("AI_OPUS_CONCURRENCY", 2)
    # Default language for user-facing bot messages: 'cs' | 'auto' | 'pl' | 'sk' | 'en'
    default_language: str = os.getenv("DEFAULT_LANGUAGE", "cs")
    language_fallback: str = os.getenv("LANGUAGE_FALLBACK", "en")  # fallback if detection fails

    # AI mention reply + personas toggles
    ai_reply_on_mention: bool = _env_bool("AI_REPLY_ON_MENTION", True)
    ai_personas_enabled: bool = _env_bool("AI_PERSONAS_ENABLED", True)
    # Separate opt-in for the one closed room; never a globally selectable style.
    degeneral_persona_enabled: bool = _env_bool("DEGENERAL_PERSONA_ENABLED", False)
    degeneral_groq_model: str = os.getenv("DEGENERAL_GROQ_MODEL", "openai/gpt-oss-120b")
    # "groq" (default) or "claude" (normal Claude chat route, best Czech).
    degeneral_provider: str = os.getenv("DEGENERAL_PROVIDER", "groq")
    degeneral_lexicon_path: str = os.getenv("DEGENERAL_LEXICON_PATH", "") or str(
        Path(__file__).resolve().parents[1] / "config" / "degeneral_lexicon.json"
    )
    WELCOME_POEM_MODEL: str = os.getenv("WELCOME_POEM_MODEL", "")

    # AI cost governance (Groq): monthly hard budget in USD.
    groq_monthly_budget_usd: float = _env_float("GROQ_MONTHLY_BUDGET_USD", 10)
    # Channels where AI replies stay serious (no personas) — CSV of channel IDs.
    serious_channel_ids: list[int] = field(
        default_factory=lambda: [int(x) for x in _split_csv("AI_SERIOUS_CHANNEL_IDS")]
    )
    # AI response cache (token savings for repeated low-temperature prompts) + input cap
    ai_cache_enabled: bool = _env_bool("AI_CACHE_ENABLED", True)
    ai_cache_ttl_seconds: int = _env_int("AI_CACHE_TTL_SECONDS", 600)
    ai_max_input_chars: int = _env_int("AI_MAX_INPUT_CHARS", 4000)
    # Chance (0..1) the bot replies to a casual mention with a random pool GIF instead of AI.
    ai_random_gif_chance: float = _env_float("AI_RANDOM_GIF_CHANCE", 0.10)

    # GIFs come from KLIPY (Tenor v2 compatible). Falls back to the old TENOR_* env
    # names so a deployment without the new key is not left without GIFs entirely.
    klipy_api_key: str = os.getenv("KLIPY_API_KEY", "") or os.getenv("TENOR_API_KEY", "") or ""
    klipy_locale: str = os.getenv("KLIPY_LOCALE", "") or os.getenv("TENOR_LOCALE", "cs_CZ")
    klipy_content_filter: str = os.getenv("KLIPY_CONTENT_FILTER", "") or os.getenv(
        "TENOR_CONTENT_FILTER", "medium"
    )

    # Optional SMTP (not used yet)
    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = _env_int("SMTP_PORT", 465)
    smtp_user: str = os.getenv("SMTP_USER", "")
    smtp_pass: str = os.getenv("SMTP_PASS", "")

    # Hall of Fame / Shame
    # Posting is off even when an old HALL_OF_FAME_CHANNEL_ID remains configured.
    hall_of_fame_enabled: bool = _env_bool("HALL_OF_FAME_ENABLED", False)
    hall_of_fame_channel_id: int = _env_int("HALL_OF_FAME_CHANNEL_ID", 0)
    fame_reaction_threshold: int = _env_int("FAME_REACTION_THRESHOLD", 20)
    # ⭐ from N people = straight into the Hall of Fame; any
    # reactions from N people = proposal for admins to approve.
    fame_star_threshold: int = _env_int("FAME_STAR_THRESHOLD", 5)
    fame_proposal_threshold: int = _env_int("FAME_PROPOSAL_THRESHOLD", 5)
    fame_max_age_days: int = _env_int("FAME_MAX_AGE_DAYS", 7)
    hall_of_fame_proposal_channel_id: int = int(
        os.getenv("HALL_OF_FAME_PROPOSAL_CHANNEL_ID", "1563181668486094848") or "0"
    )
    # Channels (and their threads) the Hall of Fame never takes posts from.
    hall_of_fame_excluded_channel_ids: list[int] = field(
        default_factory=lambda: [
            int(x)
            for x in _split_csv("HALL_OF_FAME_EXCLUDED_CHANNEL_IDS", "690424189173235763")
            if x.strip().isdigit()
        ]
    )
    hall_of_shame_channel_id: int = _env_int("HALL_OF_SHAME_CHANNEL_ID", 0)

    # Economy / XP
    xp_enabled: bool = _env_bool("XP_ENABLED", True)
    xp_message_cooldown_sec: int = _env_int("XP_MESSAGE_COOLDOWN_SEC", 15)
    xp_reaction_cooldown_sec: int = _env_int("XP_REACTION_COOLDOWN_SEC", 60)
    xp_per_message: int = _env_int("XP_PER_MESSAGE", 5)
    points_per_message: int = _env_int("POINTS_PER_MESSAGE", 1)
    xp_per_reaction_received: int = _env_int("XP_PER_REACTION_RECEIVED", 2)
    points_per_reaction_received: int = _env_int("POINTS_PER_REACTION_RECEIVED", 1)
    xp_daily_cap: int = _env_int("XP_DAILY_CAP", 500)
    # /xp daily reward (streak-based)
    daily_reward_base: int = _env_int("DAILY_REWARD_BASE", 100)
    daily_reward_streak_bonus: int = _env_int("DAILY_REWARD_STREAK_BONUS", 25)
    daily_reward_cooldown_hours: int = _env_int("DAILY_REWARD_COOLDOWN_HOURS", 24)

    # Gambling & Shop
    gambling_channel_id: int = _env_int("GAMBLING_CHANNEL_ID", 0)
    slots_min_bet_per_line: int = _env_int("SLOTS_MIN_BET_PER_LINE", 1)
    slots_max_bet_per_line: int = _env_int("SLOTS_MAX_BET_PER_LINE", 50)
    shop_announce_channel_id: int = _env_int("SHOP_ANNOUNCE_CHANNEL_ID", 0)
    casino_min_bet: int = _env_int("CASINO_MIN_BET", 1)
    casino_max_bet: int = _env_int("CASINO_MAX_BET", 1000)
    lottery_ticket_price: int = _env_int("LOTTERY_TICKET_PRICE", 10)
    lottery_interval_minutes: int = _env_int("LOTTERY_INTERVAL_MINUTES", 60)
    lottery_announce_channel_id: int = _env_int("LOTTERY_ANNOUNCE_CHANNEL_ID", 0)
