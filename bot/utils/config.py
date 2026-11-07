# bot/utils/config.py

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


@dataclass
class Config:
    # Discord
    bot_token: str = os.getenv("DISCORD_BOT_TOKEN", "")
    guild_id: int = int(os.getenv("DISCORD_GUILD_ID", "631124326522945546"))
    command_prefix: str = os.getenv("COMMAND_PREFIX", "!")

    # OAuth2
    oauth_client_id: str = os.getenv("OAUTH_CLIENT_ID", "")
    oauth_client_secret: str = os.getenv("OAUTH_CLIENT_SECRET", "")
    # Optional custom endpoints (fallback to AuthService defaults if empty)
    oauth_base_url: str = os.getenv(
        "OAUTH_BASE_URL", ""
    )  # e.g., https://vsb-discord-bot.marekhanus.cz
    oauth_authorize_url: str = os.getenv("OAUTH_AUTHORIZE_URL", "")
    oauth_token_url: str = os.getenv("OAUTH_TOKEN_URL", "")
    oauth_userinfo_url: str = os.getenv("OAUTH_USERINFO_URL", "")

    # Database (Postgres)
    db_host: str = os.getenv("DB_HOST", "postgres")
    db_port: int = int(os.getenv("DB_PORT", "5432"))
    db_name: str = os.getenv("DB_NAME", "vsb_discord")
    db_user: str = os.getenv("DB_USER", "vsb_bot")
    db_password: str = os.getenv("DB_PASSWORD", "")

    # Roles
    student_role_id: int = int(os.getenv("STUDENT_ROLE_ID", "691417700949295114"))
    teacher_role_id: int = int(os.getenv("TEACHER_ROLE_ID", "689909803119935665"))
    admin_role_id: int = int(os.getenv("ADMIN_ROLE_ID", "689908370018402343"))
    erasmus_role_id: int = int(os.getenv("ERASMUS_ROLE_ID", "690947461992284211"))
    admin_help_role_id: int = int(os.getenv("ADMIN_HELP_ROLE_ID", "691501757943250966"))
    developer_role_id: int = int(os.getenv("DEVELOPER_ROLE_ID", "692150310231212092"))
    host_role_id: int = int(os.getenv("HOST_ROLE_ID", "690325052658548756"))
    absolvent_role_id: int = int(os.getenv("ABSOLVENT_ROLE_ID", "690325135542190091"))
    moderator_role_id: int = int(os.getenv("MODERATOR_ROLE_ID", "0"))
    vip_role_id: int = int(os.getenv("VIP_ROLE_ID", "0"))
    classes_role_ids: list[int] = field(
        default_factory=lambda: [int(x) for x in _split_csv("CLASSES_ROLE_IDS")]
    )

    # Channels
    welcome_channel_id: int = int(os.getenv("WELCOME_CHANNEL_ID", "1411740046817624184"))
    bot_channel_id: int = int(os.getenv("BOT_CHANNEL_ID", "691419856632938556"))
    admin_log_channel_id: int = int(os.getenv("ADMIN_LOG_CHANNEL_ID", "0"))
    verification_channel_id: int = int(os.getenv("VERIFICATION_CHANNEL_ID", "691407527253901312"))
    teachers_accounts_channel_id: int = int(os.getenv("TEACHERS_ACCOUNTS_CHANNEL_ID", "0"))
    giveaway_channel_id: int = int(os.getenv("GIVEAWAY_CHANNEL_ID", "0"))
    vsb_news_channel_id: int = int(os.getenv("VSB_NEWS_CHANNEL_ID", "0"))
    # Public spam-trap channel. Anyone who posts here gets escalated (mute ->
    # kick -> ban); see bot/cogs/honeypot_cog.py. 0 disables the trap entirely.
    honeypot_channel_id: int = int(os.getenv("HONEYPOT_CHANNEL_ID", "1530954116191490098"))

    # Health Monitor
    # Without an explicit setting the health panel is OFF. There used to be a
    # hard-coded channel from a completely different server here; it does not
    # exist on the VŠB Discord, so the health service looked for it every minute
    # and logged an ERROR each time — 5,400 of 5,414 errors in a week were just
    # this one. That made alerting on ERROR useless.
    health_channel_id: int = int(os.getenv("HEALTH_CHANNEL_ID", "0") or "0")
    health_update_interval_s: int = int(os.getenv("HEALTH_UPDATE_INTERVAL_S", "60") or "60")
    # Optional: scrape Prometheus Node Exporter on the host for real host stats
    # node_exporter_url: str = os.getenv("NODE_EXPORTER_URL", "")  # e.g. http://host.docker.internal:9100/metrics

    # NEW: General channel for public welcomes/farewells (poems)
    general_channel_id: int = int(os.getenv("GENERAL_CHANNEL_ID", "0") or "0")

    # NEW: Help Center forum channel for the auto-answer cog
    help_center_forum_channel_id: int = int(os.getenv("HELP_CENTER_FORUM_CHANNEL_ID", "0") or "0")

    # Feature flags / toggles
    legacy_prefixes: list[str] = field(default_factory=lambda: _split_csv("LEGACY_PREFIXES"))
    tester_ids: list[int] = field(
        default_factory=lambda: [int(x) for x in _split_csv("TESTER_IDS")]
    )
    messenger_delete_after: int = int(os.getenv("MESSENGER_DELETE_AFTER", "10"))
    channel_clean_delete_after: int = int(os.getenv("CHANNEL_CLEAN_DELETE_AFTER", "120"))
    verification_teacher_url_prefix: str = os.getenv("VERIFICATION_TEACHER_URL_PREFIX", "")

    # Apps / feature flags
    app_student_verification_enabled: bool = _env_bool("APP_STUDENT_VERIFICATION_ENABLED", False)
    app_student_scraper_enabled: bool = _env_bool("APP_STUDENT_SCRAPER_ENABLED", False)

    # Moderation safety flags (see smart_moderation_service)
    # DRY-RUN / shadow mode: when True, no punitive action (ban/kick/timeout/delete)
    # is executed — actions are only logged. Default True for safety.
    mod_dry_run: bool = _env_bool("MOD_DRY_RUN", True)
    # AI moderation confidence threshold: punitive AI action only when confidence >= this.
    mod_ai_confidence_threshold: float = float(os.getenv("MOD_AI_CONFIDENCE_THRESHOLD", "0.85"))
    # Channel where moderation/dry-run/human-in-the-loop embeds are posted.
    mod_log_channel_id: int = int(os.getenv("MOD_LOG_CHANNEL_ID", "0") or "0")

    # AI providers. Inference always requires the durable shared ledger.
    groq_api_key: str = os.getenv("GROQ_API_KEY", "")
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    anthropic_workspace_id: str = os.getenv("ANTHROPIC_WORKSPACE_ID", "")
    anthropic_sonnet_model: str = os.getenv("ANTHROPIC_SONNET_MODEL", "claude-sonnet-5-5")
    anthropic_opus_model: str = os.getenv("ANTHROPIC_OPUS_MODEL", "claude-opus-5-5")
    anthropic_haiku_model: str = os.getenv("ANTHROPIC_HAIKU_MODEL", "claude-haiku-5-5")
    anthropic_timeout_seconds: float = float(os.getenv("ANTHROPIC_TIMEOUT_SECONDS", "20"))
    ai_request_deadline_seconds: float = float(os.getenv("AI_REQUEST_DEADLINE_SECONDS", "45"))
    ai_monthly_budget_usd: str = os.getenv("AI_MONTHLY_BUDGET_USD", "200")
    anthropic_monthly_budget_usd: str = os.getenv("ANTHROPIC_MONTHLY_BUDGET_USD", "190")
    ai_budget_cycle_day: int = int(os.getenv("AI_BUDGET_CYCLE_DAY", "1"))
    ai_daily_user_limit: int = int(os.getenv("AI_DAILY_USER_LIMIT", "30"))
    ai_opus_daily_user_limit: int = int(os.getenv("AI_OPUS_DAILY_USER_LIMIT", "5"))
    ai_opus_concurrency: int = int(os.getenv("AI_OPUS_CONCURRENCY", "2"))
    # Default language for user-facing bot messages (set to Czech as requested)
    default_language: str = os.getenv(
        "DEFAULT_LANGUAGE", "cs"
    )  # 'cs' | 'auto' | 'pl' | 'sk' | 'en'
    language_fallback: str = os.getenv("LANGUAGE_FALLBACK", "en")  # fallback if detection fails

    # NEW: AI mention reply + personas toggles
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

    # AI cost governance (Groq) — monthly hard budget in USD (default ~$12).
    groq_monthly_budget_usd: float = float(os.getenv("GROQ_MONTHLY_BUDGET_USD", "10") or "10")
    # Channels where AI replies stay serious (no personas) — CSV of channel IDs.
    serious_channel_ids: list[int] = field(
        default_factory=lambda: [int(x) for x in _split_csv("AI_SERIOUS_CHANNEL_IDS")]
    )
    # AI response cache (token savings for repeated low-temperature prompts) + input cap
    ai_cache_enabled: bool = _env_bool("AI_CACHE_ENABLED", True)
    ai_cache_ttl_seconds: int = int(os.getenv("AI_CACHE_TTL_SECONDS", "600") or "600")
    ai_max_input_chars: int = int(os.getenv("AI_MAX_INPUT_CHARS", "4000") or "4000")
    # Chance (0..1) the bot replies to a casual mention with a random pool GIF instead of AI.
    ai_random_gif_chance: float = float(os.getenv("AI_RANDOM_GIF_CHANCE", "0.10") or "0.10")

    # NEW: Tenor GIF integration
    # GIFs come from KLIPY (Tenor v2 compatible). Falls back to the old TENOR_* env
    # names so a deployment without the new key is not left without GIFs entirely.
    klipy_api_key: str = os.getenv("KLIPY_API_KEY", "") or os.getenv("TENOR_API_KEY", "") or ""
    klipy_locale: str = os.getenv("KLIPY_LOCALE", "") or os.getenv("TENOR_LOCALE", "cs_CZ")
    klipy_content_filter: str = os.getenv("KLIPY_CONTENT_FILTER", "") or os.getenv(
        "TENOR_CONTENT_FILTER", "medium"
    )

    # Optional SMTP (for future use)
    smtp_host: str = os.getenv("SMTP_HOST", "")
    smtp_port: int = int(os.getenv("SMTP_PORT", "465"))
    smtp_user: str = os.getenv("SMTP_USER", "")
    smtp_pass: str = os.getenv("SMTP_PASS", "")

    # Hall of Fame / Shame
    # Posting is off even when an old HALL_OF_FAME_CHANNEL_ID remains configured.
    hall_of_fame_enabled: bool = _env_bool("HALL_OF_FAME_ENABLED", False)
    hall_of_fame_channel_id: int = int(os.getenv("HALL_OF_FAME_CHANNEL_ID", "0") or "0")
    fame_reaction_threshold: int = int(os.getenv("FAME_REACTION_THRESHOLD", "20") or "20")
    # 2026-11-07 rules: ⭐ from N people = straight into the Hall of Fame; any
    # reactions from N people = proposal for admins to approve.
    fame_star_threshold: int = int(os.getenv("FAME_STAR_THRESHOLD", "5") or "5")
    fame_proposal_threshold: int = int(os.getenv("FAME_PROPOSAL_THRESHOLD", "5") or "5")
    fame_max_age_days: int = int(os.getenv("FAME_MAX_AGE_DAYS", "7") or "7")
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
    hall_of_shame_channel_id: int = int(os.getenv("HALL_OF_SHAME_CHANNEL_ID", "0") or "0")

    # Economy / XP
    xp_enabled: bool = _env_bool("XP_ENABLED", True)
    xp_message_cooldown_sec: int = int(os.getenv("XP_MESSAGE_COOLDOWN_SEC", "15") or "15")
    xp_reaction_cooldown_sec: int = int(os.getenv("XP_REACTION_COOLDOWN_SEC", "60") or "60")
    xp_per_message: int = int(os.getenv("XP_PER_MESSAGE", "5") or "5")
    points_per_message: int = int(os.getenv("POINTS_PER_MESSAGE", "1") or "1")
    xp_per_reaction_received: int = int(os.getenv("XP_PER_REACTION_RECEIVED", "2") or "2")
    points_per_reaction_received: int = int(os.getenv("POINTS_PER_REACTION_RECEIVED", "1") or "1")
    xp_daily_cap: int = int(os.getenv("XP_DAILY_CAP", "500") or "500")
    # /xp daily reward (streak-based)
    daily_reward_base: int = int(os.getenv("DAILY_REWARD_BASE", "100") or "100")
    daily_reward_streak_bonus: int = int(os.getenv("DAILY_REWARD_STREAK_BONUS", "25") or "25")
    daily_reward_cooldown_hours: int = int(os.getenv("DAILY_REWARD_COOLDOWN_HOURS", "24") or "24")

    # Gambling & Shop
    gambling_channel_id: int = int(os.getenv("GAMBLING_CHANNEL_ID", "0") or "0")
    slots_min_bet_per_line: int = int(os.getenv("SLOTS_MIN_BET_PER_LINE", "1") or "1")
    slots_max_bet_per_line: int = int(os.getenv("SLOTS_MAX_BET_PER_LINE", "50") or "50")
    shop_announce_channel_id: int = int(os.getenv("SHOP_ANNOUNCE_CHANNEL_ID", "0") or "0")
    casino_min_bet: int = int(os.getenv("CASINO_MIN_BET", "1") or "1")
    casino_max_bet: int = int(os.getenv("CASINO_MAX_BET", "1000") or "1000")
    lottery_ticket_price: int = int(os.getenv("LOTTERY_TICKET_PRICE", "10") or "10")
    lottery_interval_minutes: int = int(os.getenv("LOTTERY_INTERVAL_MINUTES", "60") or "60")
    lottery_announce_channel_id: int = int(os.getenv("LOTTERY_ANNOUNCE_CHANNEL_ID", "0") or "0")
