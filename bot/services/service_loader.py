# bot/services/service_loader.py
import contextlib
import logging
from datetime import datetime

import discord

from bot.database.database_service import database_service
from bot.services.auth_service import AuthService
from bot.services.logging_service import EmbedLogger, LogLevel
from bot.services.onboarding_service import OnboardingService
from bot.services.smart_moderation_service import SmartModerationService
from bot.utils.ai_helper import get_ai_service, init_ai_service
from bot.utils.background import spawn
from bot.utils.webserver import OAuthWebServer

logger = logging.getLogger(__name__)

_onboarding = None
_moderation = None
_initialization_start = None


async def init_core_services(bot: discord.Client, config):
    """Initialize core services with comprehensive logging"""
    global _initialization_start
    _initialization_start = datetime.utcnow()

    logger.info("Starting core services initialization...")

    # Initialize database first
    try:
        logger.info("Initializing database service...")
        start_time = datetime.utcnow()
        await database_service.initialize()
        db_init_time = (datetime.utcnow() - start_time).total_seconds()
        logger.info(f"Database service initialized in {db_init_time:.2f}s")
    except Exception as e:
        logger.error(f"Failed to initialize database service: {e}")
        raise

    # Verification tables the auth flow writes to; every other module
    # creates its own tables in its own ensure_schema().
    from bot.database.queries.core_schema_queries import CoreSchemaQueries

    await CoreSchemaQueries.ensure_schema(database_service.pool)

    # Create logger object but DO NOT require cache here.
    embed_logger = None
    if config.admin_log_channel_id and int(config.admin_log_channel_id) != 0:
        try:
            logger.info(f"Creating embed logger for channel {config.admin_log_channel_id}...")
            embed_logger = EmbedLogger(bot, int(config.admin_log_channel_id))
            # defer embed_logger.setup() to post-login stage where fetch_channel will succeed
            logger.info("Embed logger created (setup deferred to post-login)")
        except Exception as e:
            logger.warning(f"Failed to create embed logger: {e}")
    else:
        logger.info("Admin log channel not configured - running without embed logging")

    # Initialize authentication service
    try:
        logger.info("Initializing authentication service...")
        start_time = datetime.utcnow()
        auth = AuthService(bot, database_service.pool, embed_logger)
        await auth.setup()
        auth_init_time = (datetime.utcnow() - start_time).total_seconds()
        logger.info(f"Authentication service initialized in {auth_init_time:.2f}s")
    except Exception as e:
        logger.error(f"Failed to initialize authentication service: {e}")
        if embed_logger:
            with contextlib.suppress(Exception):
                await embed_logger.log_error(
                    service="Service Loader",
                    error=e,
                    context="Authentication service initialization failed",
                )
        raise

    # Initialize web server
    try:
        logger.info("Initializing OAuth web server...")
        start_time = datetime.utcnow()
        web = OAuthWebServer(auth)
        await web.start()
        web_init_time = (datetime.utcnow() - start_time).total_seconds()
        logger.info(f"OAuth web server started in {web_init_time:.2f}s")
    except Exception as e:
        logger.error(f"Failed to start OAuth web server: {e}")
        if embed_logger:
            with contextlib.suppress(Exception):
                await embed_logger.log_error(
                    service="Service Loader",
                    error=e,
                    context="OAuth web server initialization failed",
                )
        raise

    # Initialize onboarding service
    try:
        logger.info("Initializing onboarding service...")
        global _onboarding
        _onboarding = OnboardingService(config)
        if embed_logger:
            _onboarding.set_logger(embed_logger)
        logger.info("Onboarding service initialized")
    except Exception as e:
        logger.error(f"Failed to initialize onboarding service: {e}")
        if embed_logger:
            with contextlib.suppress(Exception):
                await embed_logger.log_error(
                    service="Service Loader",
                    error=e,
                    context="Onboarding service initialization failed",
                )
        # Don't raise - onboarding is not critical

    # --- Shared bot <-> web contract tables (docs/2026-07-28-db-kontrakt-web.md)
    # The bot OWNS these four tables and creates them here, with the same
    # ensure_schema mechanism every other table uses. Non-fatal: if the DDL
    # fails the bot keeps running exactly as before, only the web-facing
    # features degrade (the web is required to tolerate `undefined_table`).
    try:
        from bot.database.queries.bot_actions_queries import BotActionsQueries
        from bot.database.queries.bot_config_queries import BotConfigQueries
        from bot.database.queries.moderation_queue_queries import ModerationQueueQueries
        from bot.database.queries.panel_publish_queries import PanelPublishQueries
        from bot.database.queries.user_warning_state_queries import UserWarningStateQueries

        pool = database_service.pool
        await ModerationQueueQueries.ensure_schema(pool)
        await BotConfigQueries.ensure_schema(pool)
        await UserWarningStateQueries.ensure_schema(pool)
        from bot.database.queries.log_panel_queries import LogPanelQueries

        await LogPanelQueries.ensure_schema(pool)
        # AI preferences (language, memory, direct mode). These used to be created
        # lazily on the first conversation - so after a deploy the column did not
        # exist for a while and the feature depending on it silently did nothing.
        # Exactly the kind of bug you only notice when someone complains the
        # toggle does not work.
        from bot.database.queries.ai_prefs_queries import AIPrefsQueries

        await AIPrefsQueries.ensure_schema(pool)
        await PanelPublishQueries.ensure_schema(pool)
        await BotActionsQueries.ensure_schema(pool)

        # Re-verification campaign state. It used to live in JSON files inside a
        # container without `/app/data` mounted - the first Watchtower update
        # would have silently discarded the role backups of thousands of people.
        from bot.database.queries.reverification_queries import ReverificationQueries

        await ReverificationQueries.ensure_schema(pool)

        # Incidents from repeated errors (bot_incidents).
        from bot.services.incident_service import IncidentQueries

        await IncidentQueries.ensure_schema(pool)

        logger.info(
            "Web-contract schema ready (moderation_queue, bot_config, "
            "user_warning_state, panel_publish_queue, bot_actions, reverification_*)"
        )
    except Exception as e:
        logger.error(f"Failed to ensure web-contract schema (non-fatal): {e}")

    # --- Postgres log sink (bot_logs) -------------------------------------
    # Attached to the ROOT logger next to stdout/bot.log and the Discord log
    # threads. Created only now, because before this point there is no pool to
    # write into. Failure here must never stop the bot from starting.
    try:
        from bot.services.bot_log_sink import BotLogSink, set_log_sink

        log_sink = BotLogSink(lambda: database_service.pool)
        await log_sink.setup()
        set_log_sink(log_sink)
    except Exception as e:
        logger.error(f"Failed to start DB log sink (non-fatal): {e}")

    # Ensure KB schema (extensions, tables, indexes) so Help-Center is ready
    try:
        if database_service.pool is not None:
            from bot.database.queries.kb_queries import KBQueries

            logger.info("Ensuring KB schema (extensions, tables, indexes)...")
            await KBQueries.ensure_schema(database_service.pool)
            logger.info("KB schema ready")
    except Exception as e:
        logger.error(f"Failed to ensure KB schema (non-fatal): {e}")
        if embed_logger:
            with contextlib.suppress(Exception):
                await embed_logger.log_error(
                    service="Service Loader", error=e, context="KB schema bootstrap failed"
                )

    # Log successful core services initialization
    total_init_time = (datetime.utcnow() - _initialization_start).total_seconds()
    logger.info(f"Core services initialization completed in {total_init_time:.2f}s")

    # Fold into the single self-updating startup status embed when available
    # (bot._update_startup_status), instead of a standalone "Core Services
    # Initialized" embed. Graceful fallback to a one-off log otherwise.
    await _update_startup(
        bot,
        embed_logger,
        "Core services ready",
        Database=f"✅ {db_init_time:.2f}s",
        Authentication=f"✅ {auth_init_time:.2f}s",
        Web_Server=f"✅ {web_init_time:.2f}s",
    )

    return embed_logger, auth, web


async def _update_startup(bot, embed_logger, phase: str, **fields):
    """
    Drive the bot's single self-updating startup status embed if the helper is
    present (graceful). Falls back to nothing when neither the bot helper nor a
    logger is available — startup phases are not critical to persist.
    """
    helper = getattr(bot, "_update_startup_status", None)
    if helper is not None:
        try:
            await helper(phase, level=LogLevel.SUCCESS, **fields)
            return
        except Exception as e:
            logger.debug(f"Startup status update failed (non-fatal): {e}")


async def init_community_cogs(bot: discord.Client, embed_logger: EmbedLogger | None) -> float:
    """
    Adds community cogs including auth management
    """
    from datetime import datetime

    t0 = datetime.utcnow()
    try:
        # Ensure DB schemas
        from bot.database.queries.economy_queries import EconomyQueries
        from bot.database.queries.hof_queries import HOFQueries
        from bot.database.queries.shame_queries import ShameQueries
        from bot.database.queries.shop_queries import ShopQueries

        await HOFQueries.ensure_schema(database_service.pool)
        await ShameQueries.ensure_schema(database_service.pool)
        await EconomyQueries.ensure_schema(database_service.pool)
        await ShopQueries.ensure_schema(database_service.pool)

        from bot.database.queries.reaction_roles_queries import ReactionRolesQueries

        await ReactionRolesQueries.ensure_schema(database_service.pool)

        from bot.database.queries.gifpool_queries import GifPoolQueries

        await GifPoolQueries.ensure_schema(database_service.pool)

        # Import and add cogs
        from bot.cogs.auth_management_cog import AuthManagementCog
        from bot.cogs.economy_cog import EconomyCog
        from bot.cogs.hall_of_fame_cog import HallOfFameCog
        from bot.cogs.hall_of_shame_cog import HallOfShameCog
        from bot.cogs.health_cog import HealthCog
        from bot.cogs.welcome_cog import WelcomeCog

        # Each cog wrapped individually so one bad cog cannot abort the rest
        # (an exception in e.g. ShopCog.cog_load used to skip ~20 later cogs).
        # Counts for the run panel. Each cog used to report its own message to
        # Discord; twenty-three lines of "Loaded cog: X" are an application log,
        # not information for a human. Only the summary and the failures matter.
        nacteno = {"ok": 0, "chyb": 0, "posledni": None}

        async def _try_add(label, factory):
            try:
                await bot.add_cog(factory())
                logger.info(f"Loaded cog: {label}")
                nacteno["ok"] += 1
            except Exception as exc:
                logger.error(f"Failed to load cog {label}: {exc}")
                nacteno["chyb"] += 1
                nacteno["posledni"] = f"{label}: {exc}"

        await _try_add("WelcomeCog", lambda: WelcomeCog(bot))
        await _try_add("HallOfFameCog", lambda: HallOfFameCog(bot))
        await _try_add("HallOfShameCog", lambda: HallOfShameCog(bot))

        # Hall of Shame renderer for OUR moderation actions. Discord's AutoMod
        # already posts its own (system, type 24) alerts into the same channel;
        # this covers what AutoMod structurally cannot see — the honeypot, our
        # spam heuristics and manual staff actions.
        from bot.services.shame_reporter import ShameReporter, set_shame_reporter

        set_shame_reporter(ShameReporter(bot, getattr(bot.config, "hall_of_shame_channel_id", 0)))
        await _try_add("EconomyCog", lambda: EconomyCog(bot))
        # /casino, /gamble and /shop are switched off (owner decision
        # 2026-11-07). The cogs and their tables stay, so turning them back on
        # is just re-adding the three _try_add lines.
        await _try_add("HealthCog", lambda: HealthCog(bot, bot.config))
        await _try_add(
            "AuthManagementCog",
            lambda: AuthManagementCog(
                bot=bot,
                db_pool=database_service.pool,
                config=bot.config,
                embed_logger=embed_logger,
            ),
        )

        from bot.cogs.daily18_cog import Daily18Cog
        from bot.cogs.diagnostics_cog import DiagnosticsCog
        from bot.cogs.events_cog import EventsCog
        from bot.cogs.giveaway_cog import GiveawayCog
        from bot.cogs.help_center_cog import HelpCenterCog
        from bot.cogs.honeypot_cog import HoneypotCog
        from bot.cogs.ip_ban_cog import IPBanCog
        from bot.cogs.leveling_cog import LevelingCog
        from bot.cogs.onboarding_extras_cog import OnboardingExtrasCog
        from bot.cogs.price_watch_cog import PriceWatchCog
        from bot.cogs.reaction_roles_cog import ReactionRolesCog
        from bot.cogs.self_roles_cog import SelfRolesCog
        from bot.cogs.server_log_cog import ServerLogCog
        from bot.cogs.stats_cog import StatsCog
        from bot.cogs.temp_voice_cog import TempVoiceCog
        from bot.cogs.ticket_cog import TicketCog
        from bot.cogs.utility_cog import UtilityCog
        from bot.cogs.vsb_panels_cog import VSBPanelsCog

        await _try_add("LevelingCog", lambda: LevelingCog(bot))
        await _try_add("ReactionRolesCog", lambda: ReactionRolesCog(bot))
        await _try_add("UtilityCog", lambda: UtilityCog(bot))
        await _try_add("GiveawayCog", lambda: GiveawayCog(bot))
        await _try_add("StatsCog", lambda: StatsCog(bot))
        await _try_add("HelpCenterCog", lambda: HelpCenterCog(bot))
        await _try_add("ServerLogCog", lambda: ServerLogCog(bot))
        await _try_add("DiagnosticsCog", lambda: DiagnosticsCog(bot))
        await _try_add("OnboardingExtrasCog", lambda: OnboardingExtrasCog(bot))
        await _try_add("TicketCog", lambda: TicketCog(bot))
        await _try_add("SelfRolesCog", lambda: SelfRolesCog(bot))
        await _try_add("TempVoiceCog", lambda: TempVoiceCog(bot))
        await _try_add("EventsCog", lambda: EventsCog(bot))
        await _try_add("PriceWatchCog", lambda: PriceWatchCog(bot))
        await _try_add("HoneypotCog", lambda: HoneypotCog(bot))
        await _try_add("Daily18Cog", lambda: Daily18Cog(bot))
        await _try_add("VSBPanelsCog", lambda: VSBPanelsCog(bot))
        await _try_add("IPBanCog", lambda: IPBanCog(bot))
        from bot.cogs.web_panels_cog import WebPanelsCog

        # After VSBPanelsCog: it owns _apply_role_diff and the standing panels.
        await _try_add("WebPanelsCog", lambda: WebPanelsCog(bot))
        from bot.cogs.bot_actions_cog import BotActionsCog

        # Last of the queue consumers: `resync_panels` calls into WebPanelsCog,
        # and `ip_ban` into IPBanCog's service, so both must already exist.
        await _try_add("BotActionsCog", lambda: BotActionsCog(bot))
        from bot.cogs.messages_cog import MessagesCog

        # Welcome/farewell messages, autoroles, keywords and scheduled messages.
        # After WelcomeCog: the `messages.welcome.replaces_poem` section decides
        # which of the two writes the welcome, and WelcomeCog asks the config.
        await _try_add("MessagesCog", lambda: MessagesCog(bot))
        from bot.cogs.gifpool_cog import GifPoolCog

        await _try_add("GifPoolCog", lambda: GifPoolCog(bot))

        dt = (datetime.utcnow() - t0).total_seconds()
        logger.info(f"Community cogs loaded in {dt:.2f}s")

        # Knowledge base articles maintained as Markdown in kb/ (see kb/README.md).
        if database_service.pool is not None:
            from bot.services.kb_service import sync_kb_directory

            spawn(sync_kb_directory(database_service.pool), name="kb-sync")

        # Counts for the run panel held by `main._update_startup_status`.
        # No separate panel is created here on purpose - one updated embed already
        # exists and a second one would be exactly the problem the logging rework
        # was meant to solve.
        if hasattr(bot, "_update_startup_status"):
            try:
                await bot._update_startup_status(
                    "Rozšíření načtena",
                    rozsireni=(
                        f"{nacteno['ok']} načteno"
                        + (f" · ⚠️ {nacteno['chyb']} selhalo" if nacteno["chyb"] else "")
                    ),
                    **({"posledni_chyba": nacteno["posledni"]} if nacteno["posledni"] else {}),
                )
            except Exception as e:
                logger.debug("Panel běhu se nepovedl: %s", e)

        try:
            health_cog = bot.get_cog("HealthCog")
            health = getattr(health_cog, "health", None)
            if health:
                db_ok = database_service.pool is not None
                health.register_service(
                    "Database", ok=db_ok, details="pool ready" if db_ok else "no pool"
                )

                auth_ok = hasattr(bot, "auth_service") and bot.auth_service is not None
                web_ok = hasattr(bot, "web_server") and bot.web_server is not None
                onb_ok = get_onboarding() is not None
                health.register_service(
                    "Authentication", ok=auth_ok, details="ready" if auth_ok else "not initialized"
                )
                health.register_service(
                    "Web Server", ok=web_ok, details="running" if web_ok else "not started"
                )
                health.register_service(
                    "Onboarding", ok=onb_ok, details="ready" if onb_ok else "not initialized"
                )

                ai_srv = get_ai_service()
                ai_ok = bool(ai_srv and (ai_srv.groq_api_key or ai_srv.anthropic_api_key))
                mod = get_moderation()
                mod_ok = bool(mod and mod.config.get("enabled"))
                health.register_service(
                    "AI Service", ok=ai_ok, details="configured" if ai_ok else "missing key"
                )
                health.register_service(
                    "Moderation",
                    ok=mod_ok,
                    details=f"v{mod.config.get('version','?')}" if mod else "not loaded",
                )
        except Exception as e:
            logger.warning(f"Health registry preload failed: {e}")

        # Fold into the single startup status embed (community cog count) rather
        # than a separate "Community Cogs Loaded" channel-listing embed.
        await _update_startup(
            bot,
            embed_logger,
            "Community cogs loaded",
            Community_Cogs=f"✅ {dt:.2f}s",
        )
        return dt
    except Exception as e:
        logger.error(f"Failed to load community cogs: {e}")
        if embed_logger:
            await embed_logger.log_error(
                service="Service Loader", error=e, context="Failed to load community cogs"
            )
        return 0.0


async def init_ai_and_moderation(bot: discord.Client, embed_logger: EmbedLogger | None):
    """Initialize AI and moderation services with logging, then community cogs"""
    logger.info("Starting AI and moderation services initialization...")
    start_time = datetime.utcnow()

    ai_init_time = 0.0
    mod_init_time = 0.0

    # Initialize AI service
    try:
        logger.info("Initializing AI service...")
        ai_start = datetime.utcnow()
        await init_ai_service(embed_logger)
        ai_init_time = (datetime.utcnow() - ai_start).total_seconds()
        logger.info(f"AI service initialized in {ai_init_time:.2f}s")

        # Wire Groq cost governance + serious-channel list onto the AI service.
        try:
            from bot.services.groq_usage_service import GroqUsageService
            from bot.utils.ai_helper import get_ai_service
            from bot.utils.config import Config as _Cfg

            _cfg = _Cfg()
            _usage = GroqUsageService()
            await _usage.setup(embed_logger)
            _ai = get_ai_service()
            if _ai:
                _ai.serious_channel_ids = set(_cfg.serious_channel_ids or [])
                bot.ai_budget_service = _ai.budget_service
            bot.groq_usage_service = _usage
            logger.info(
                "AI shared ledger wired (Groq envelope $%.2f/mo, %d serious channels)",
                _cfg.groq_monthly_budget_usd,
                len(_cfg.serious_channel_ids or []),
            )
        except Exception as e:
            logger.warning(f"Groq usage service wiring failed (non-fatal): {e}")
    except Exception as e:
        logger.error(f"Failed to initialize AI service: {e}")
        if embed_logger:
            with contextlib.suppress(Exception):
                await embed_logger.log_error(
                    service="Service Loader", error=e, context="AI service initialization failed"
                )
        # Don't raise - AI is not critical for basic bot operation

    # Initialize moderation service
    try:
        logger.info("Initializing smart moderation service...")
        mod_start = datetime.utcnow()
        global _moderation
        _moderation = SmartModerationService()  # create the instance

        # PASS the embed logger and the bot -> setup adds listeners
        await _moderation.setup(bot, embed_logger)

        # optional: store on the bot for other cogs
        bot.moderation_service = _moderation

        mod_init_time = (datetime.utcnow() - mod_start).total_seconds()
        logger.info(f"Smart moderation service initialized in {mod_init_time:.2f}s")

        # Configuration overlay from the web (bot_config). The defaults snapshot
        # MUST be taken before any overlay is applied — it is the whitelist and
        # the rollback target. Non-fatal: without it the bot simply runs the
        # plain moderation.json.
        try:
            import copy as _copy

            from bot.services.bot_config_service import BotConfigService, set_config_service

            config_service = BotConfigService(
                lambda: database_service.pool,
                _copy.deepcopy(_moderation.config),
                apply_callback=_moderation.apply_effective_config,
            )
            await config_service.setup()
            set_config_service(config_service)
            bot.bot_config_service = config_service
            logger.info(
                "Bot config overlay active (v%s, reload every 60s)",
                config_service.effective.get("version", "?"),
            )
        except Exception as e:
            logger.error(f"Failed to start bot_config overlay (non-fatal): {e}")
    except Exception as e:
        logger.error(f"Failed to initialize moderation service: {e}")
        if embed_logger:
            with contextlib.suppress(Exception):
                await embed_logger.log_error(
                    service="Service Loader",
                    error=e,
                    context="Moderation service initialization failed",
                )
        # Don't raise - moderation is not critical for basic bot operation

    # Load community cogs (Welcome + Help-Center)
    try:
        await init_community_cogs(bot, embed_logger)
    except Exception as e:
        logger.warning(f"Community cogs load raised: {e}")

    # Log AI and moderation initialization
    total_ai_mod_time = (datetime.utcnow() - start_time).total_seconds()
    logger.info(f"AI and moderation services initialization completed in {total_ai_mod_time:.2f}s")

    try:
        from bot.utils.ai_helper import get_ai_service

        ai_service = get_ai_service()
        ai_status = (
            "✅ Ready"
            if ai_service and (ai_service.groq_api_key or ai_service.anthropic_api_key)
            else "⚠️ No API key"
        )
        mod_status = (
            "✅ Ready" if _moderation and _moderation.config.get("enabled") else "⚠️ Disabled"
        )

        # Fold into the single startup status embed instead of a standalone
        # "AI & Moderation Services Initialized" embed.
        await _update_startup(
            bot,
            embed_logger,
            "AI & moderation ready",
            AI_Service=f"{ai_status} ({ai_init_time:.2f}s)",
            Moderation=f"{mod_status} ({mod_init_time:.2f}s)",
        )
    except Exception as e:
        logger.warning(f"Failed to log AI/moderation initialization: {e}")


def get_onboarding():
    """Get the onboarding service instance"""
    return _onboarding


def get_moderation():
    """Get the moderation service instance"""
    return _moderation


async def get_service_status() -> dict:
    """Get status of all services"""
    global _initialization_start

    status = {
        "initialization_time": None,
        "database": {"status": "unknown"},
        "authentication": {"status": "unknown"},
        "web_server": {"status": "unknown"},
        "onboarding": {"status": "unknown"},
        "ai_service": {"status": "unknown"},
        "moderation": {"status": "unknown"},
    }

    if _initialization_start:
        uptime = (datetime.utcnow() - _initialization_start).total_seconds()
        status["initialization_time"] = f"{uptime:.2f}s ago"
        status["uptime_seconds"] = uptime

    # Check database service
    try:
        if database_service.pool:
            health = await database_service.health_check()
            status["database"] = {
                "status": "healthy" if health else "unhealthy",
                "pool_size": (
                    database_service.pool._size
                    if hasattr(database_service.pool, "_size")
                    else "unknown"
                ),
            }
    except Exception as e:
        status["database"] = {"status": "error", "error": str(e)}

    # Check onboarding service
    if _onboarding:
        status["onboarding"] = {"status": "ready"}

    # Check AI service
    try:
        from bot.utils.ai_helper import get_ai_service

        ai_service = get_ai_service()
        if ai_service:
            usage_stats = await ai_service.get_usage_stats()
            status["ai_service"] = {
                "status": usage_stats.get("service_status", "unknown"),
                "requests_last_hour": usage_stats.get("requests_last_hour", 0),
                "available_models": usage_stats.get("available_models", 0),
                "provider": usage_stats.get("provider", "local"),
                "model": str(usage_stats.get("model") or "unavailable"),
                "fallback_reason": usage_stats.get("fallback_reason", ""),
            }
    except Exception as e:
        status["ai_service"] = {"status": "error", "error": str(e)}

    # Check moderation service
    if _moderation:
        try:
            mod_stats = _moderation.get_moderation_stats()
            status["moderation"] = {
                "status": "enabled" if mod_stats.get("enabled") else "disabled",
                "version": mod_stats.get("version", "unknown"),
                "ai_calls_today": mod_stats.get("ai_calls_today", 0),
                "users_warned": mod_stats.get("total_users_warned", 0),
            }
        except Exception as e:
            status["moderation"] = {"status": "error", "error": str(e)}

    return status


async def log_service_status(embed_logger: EmbedLogger):
    """Log current service status"""
    if not embed_logger:
        return

    try:
        status = await get_service_status()

        fields = {}
        for service_name, service_info in status.items():
            if service_name in ["initialization_time", "uptime_seconds"]:
                continue

            service_status = service_info.get("status", "unknown")
            if (
                service_status == "healthy"
                or service_status == "ready"
                or service_status == "enabled"
            ):
                status_emoji = "✅"
            elif service_status == "disabled":
                status_emoji = "⚠️"
            elif service_status == "error" or service_status == "unhealthy":
                status_emoji = "❌"
            else:
                status_emoji = "❓"

            fields[service_name.replace("_", " ").title()] = f"{status_emoji} {service_status}"

        if status.get("uptime_seconds"):
            uptime = status["uptime_seconds"]
            fields["Uptime"] = f"{uptime//3600:.0f}h {(uptime%3600)//60:.0f}m {uptime%60:.0f}s"

        await embed_logger.log_custom(
            service="Service Loader",
            title="Service Status Check",
            description="Current status of all bot services",
            level=LogLevel.INFO,
            fields=fields,
        )

    except Exception as e:
        logger.error(f"Failed to log service status: {e}")
        await embed_logger.log_error(
            service="Service Loader", error=e, context="Failed to generate service status report"
        )


async def shutdown_services(embed_logger: EmbedLogger | None = None):
    """Gracefully shutdown all services"""
    logger.info("Starting graceful service shutdown...")

    if embed_logger:
        await embed_logger.log_custom(
            service="Service Loader",
            title="Service Shutdown Initiated",
            description="Gracefully shutting down all bot services",
            level=LogLevel.WARNING,
            fields={"Status": "🔴 Shutting down..."},
        )

    shutdown_errors = []

    # Shutdown moderation service
    if _moderation:
        try:
            logger.info("Shutting down moderation service...")
            stop = getattr(_moderation, "stop", None)
            if stop:
                await stop()
            logger.info("Moderation service stopped")
        except Exception as e:
            shutdown_errors.append(f"Moderation: {e}")
            logger.error(f"Error shutting down moderation service: {e}")

    # Stop the config poll loop
    try:
        from bot.services.bot_config_service import get_config_service, set_config_service

        cfg_service = get_config_service()
        if cfg_service:
            await cfg_service.stop()
            set_config_service(None)
    except Exception as e:
        shutdown_errors.append(f"BotConfig: {e}")
        logger.error(f"Error stopping bot config service: {e}")

    # Detach + final flush of the DB log sink BEFORE the pool goes away, so the
    # shutdown lines themselves still make it into bot_logs.
    try:
        from bot.services.bot_log_sink import get_log_sink, set_log_sink

        sink = get_log_sink()
        if sink:
            await sink.stop()
            set_log_sink(None)
    except Exception as e:
        shutdown_errors.append(f"LogSink: {e}")
        logger.error(f"Error stopping DB log sink: {e}")

    # Shutdown database service
    try:
        logger.info("Shutting down database service...")
        await database_service.close()
        logger.info("Database service shutdown complete")
    except Exception as e:
        shutdown_errors.append(f"Database: {e}")
        logger.error(f"Error shutting down database service: {e}")

    if embed_logger and not shutdown_errors:
        await embed_logger.log_custom(
            service="Service Loader",
            title="Service Shutdown Complete",
            description="All services shutdown gracefully",
            level=LogLevel.SUCCESS,
            fields={"Status": "🔴 All services stopped"},
        )
    elif embed_logger and shutdown_errors:
        await embed_logger.log_custom(
            service="Service Loader",
            title="Service Shutdown with Errors",
            description="Some services encountered errors during shutdown",
            level=LogLevel.ERROR,
            fields={"Errors": "\n".join(shutdown_errors), "Status": "🔴 Shutdown with issues"},
        )

    logger.info(f"Service shutdown complete. Errors: {len(shutdown_errors)}")
    return len(shutdown_errors) == 0
