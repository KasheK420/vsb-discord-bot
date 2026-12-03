"""Entry point: builds the bot, initialises services, loads cogs, syncs slash commands.

Run with ``python -m bot.main``. Slash commands are synced to the single
configured guild first; shutdown is graceful (see ``VSBBot.close``).
"""

import asyncio
import contextlib
import logging
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path

import discord
from discord.ext import commands

# Makes ``python bot/main.py`` work as well as ``python -m bot.main``.
sys.path.append(str(Path(__file__).parent.parent))

from bot.cogs.ai import AICog
from bot.database.database_service import database_service
from bot.services.auth_service import AuthService
from bot.services.logging_service import EmbedLogger, LogLevel
from bot.utils.app_command_errors import VSBCommandTree
from bot.utils.background import spawn
from bot.utils.config import Config
from bot.utils.logging_config import setup_logging
from bot.utils.mention_guard import SAFE_MENTIONS
from bot.utils.webserver import OAuthWebServer

setup_logging()
logger = logging.getLogger(__name__)


def _utcnow_naive() -> datetime:
    """Naive UTC "now". ``startup_time`` is read by other modules that subtract
    a naive ``datetime.utcnow()`` from it, so it must stay naive."""
    return datetime.now(UTC).replace(tzinfo=None)


class VSBBot(commands.Bot):
    """The Discord client: owns the services and the ordered startup/shutdown."""

    def __init__(self, config: Config):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.guilds = True
        intents.reactions = True
        # Default allowed mentions for the whole bot. Without it, every send
        # without an explicit value gets Discord's default, i.e. "ping whatever
        # you want" — and ``AllowedMentions(users=True)`` at the caller does not
        # save it, because in discord.py that also means [everyone, users, roles].
        # See bot/utils/mention_guard.py.
        super().__init__(
            command_prefix=config.command_prefix,
            intents=intents,
            allowed_mentions=SAFE_MENTIONS,
            # The default !help listed staff-only prefix commands to everyone.
            help_command=None,
            tree_cls=VSBCommandTree,
        )
        self.config = config
        self.db_service = database_service
        self.embed_logger: EmbedLogger | None = None
        self.auth_service: AuthService | None = None
        self.web_server: OAuthWebServer | None = None
        self.startup_time = None
        # Accumulated startup phase fields for the single self-updating
        # "Bot Startup" status embed (replaces the old ~8-embed cascade).
        self._startup_status_fields: dict[str, str] = {}

    async def _update_startup_status(
        self,
        phase: str,
        *,
        level: "LogLevel | None" = None,
        **fields: str,
    ):
        """
        Maintain ONE self-updating startup status embed (key="bot_startup")
        instead of emitting a separate embed per startup phase.

        Each call records the current `phase` plus any extra fields and edits
        the same message in place via EmbedLogger.update_status. Falls back
        gracefully (does nothing) if the logger lacks update_status (older
        logger) or is not configured.
        """
        if not self.embed_logger:
            return
        # Graceful fallback: legacy logger without the v2 self-update API.
        if not hasattr(self.embed_logger, "update_status"):
            return

        self._startup_status_fields["Phase"] = phase
        self._startup_status_fields.setdefault("start", self.startup_time)
        for k, v in fields.items():
            self._startup_status_fields[k.replace("_", " ")] = str(v)

        try:
            # Via `panel`, not `update_status`: rendering is done by `postav_beh`,
            # which shows the three important ones of the twenty collected
            # fields. The rest (Bot ID, Cached Users, Global Scope…) is
            # interesting once a year and is in the application log.
            from bot.utils.log_panels import PANEL_BEH, postav_beh

            await self.embed_logger.panel(
                PANEL_BEH, postav_beh(dict(self._startup_status_fields)), trvaly=False
            )
        except Exception as e:
            logging.getLogger(__name__).debug(f"Startup status update failed: {e}")

    async def setup_hook(self):
        """Called when the bot is starting up"""
        logger.info("Bot setup hook called - initializing services...")

        self.startup_time = _utcnow_naive()

        # Honeypot channel: the guard over Messageable.send is installed as the
        # very first thing after startup, before cogs load and any loop starts.
        # From this moment on there is no path in the process to send a message
        # into the trap — neither from the config nor from a cog yet to be created.
        from bot.utils.channel_guard import install_global_guard

        install_global_guard(self)

        # Init core infra (DB, auth, web). Do NOT touch guild/channel here.
        try:
            from bot.services.service_loader import init_ai_and_moderation, init_core_services

            self.embed_logger, self.auth_service, self.web_server = await init_core_services(
                self, self.config
            )
            await init_ai_and_moderation(self, self.embed_logger)

            logger.info("Core services initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize core services: {e}")
            raise

        # Schedule post-login init that runs AFTER we're actually connected
        spawn(self._post_login_init())

    async def _post_login_init(self):
        """Post-login initialization after bot is connected"""
        await self.wait_until_ready()
        from bot.services.service_loader import get_onboarding

        # --- Ensure the embed logger is actually set up (idempotent) ---
        if self.embed_logger:
            try:
                # setup() safely retries fetch_channel and marks _setup_done
                await self.embed_logger.setup()
            except Exception as e:
                logging.getLogger(__name__).warning(f"Embed logger setup failed: {e}")

        # Begin the single self-updating startup status embed.
        await self._update_startup_status(
            "Post-login init",
            Bot_User=f"{self.user.name}#{self.user.discriminator}",
            Bot_ID=str(self.user.id),
            Guild_Count=str(len(self.guilds)),
        )

        # --- Validate configured entities (channels, roles, users) ---
        try:
            await self._validate_config_entities()
        except Exception as e:
            logging.getLogger(__name__).warning(f"Config entity validation failed: {e}")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Bot Startup", error=e, context="Config entity validation failed"
                )

        # Load cogs (slash-only) here to avoid cache issues
        try:
            from bot.cogs.admin import AdminCog
            from bot.cogs.verification import VerificationCog

            # If logger was not created earlier, try once more here
            if (
                self.embed_logger is None
                and self.config.admin_log_channel_id
                and int(self.config.admin_log_channel_id) != 0
            ):
                try:
                    from bot.services.logging_service import EmbedLogger

                    self.embed_logger = EmbedLogger(self, int(self.config.admin_log_channel_id))
                    await self.embed_logger.setup()
                    await self.embed_logger.log_custom(
                        service="Bot Startup",
                        title="Logger Initialized (Retry)",
                        description="Admin logger initialized after bot ready",
                        level=LogLevel.SUCCESS,
                        fields={
                            "Channel ID": str(self.config.admin_log_channel_id),
                            "Setup Method": "Post-ready initialization",
                        },
                    )
                except Exception as e:
                    logging.getLogger(__name__).warning(
                        f"Admin log channel {self.config.admin_log_channel_id} not available: {e}"
                    )

            # One failing cog must not take the other two down with it.
            for make_cog in (
                lambda: AdminCog(self),
                lambda: VerificationCog(self, get_onboarding()),
                lambda: AICog(self),
            ):
                try:
                    await self.add_cog(make_cog())
                except Exception as cog_error:
                    logger.exception("Failed to load cog: %s", cog_error)
                    if self.embed_logger:
                        await self.embed_logger.log_error(
                            service="Bot Startup", error=cog_error, context="Cog load failed"
                        )

            await self._update_startup_status(
                "Cogs loaded",
                level=LogLevel.SUCCESS,
                Cogs_Loaded=str(len(self.cogs)),
            )

            logger.info(f"Loaded {len(self.cogs)} cogs successfully")

        except Exception as e:
            logger.error(f"Failed to load cogs: {e}")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Bot Startup",
                    error=e,
                    context="Failed to load bot cogs during post-login initialization",
                )

        # Guild-first slash sync (cache-independent)
        await self._sync_app_commands()

        # Ensure welcome message now that we're connected
        try:
            onboarding = get_onboarding()
            if onboarding:
                await onboarding.ensure_verification_message(self)
                await self._update_startup_status(
                    "Onboarding ready",
                    level=LogLevel.SUCCESS,
                    Welcome_Channel=f"<#{self.config.welcome_channel_id}>",
                )
        except Exception as e:
            logger.error(f"Failed to ensure welcome message: {e}")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Bot Startup",
                    error=e,
                    context="Failed to ensure welcome message in post-login initialization",
                )

    async def _validate_config_entities(self):
        """
        Validate all configured IDs (channels, roles, users) exist and are accessible.
        Posts a summary embed to the admin log channel if available.
        """
        results = {
            "channels_ok": [],
            "channels_fail": [],
            "roles_ok": [],
            "roles_fail": [],
            "users_ok": [],
            "users_fail": [],
            "guild_ok": None,
            "guild_fail": None,
        }

        # Resolve guild
        guild = self.get_guild(int(self.config.guild_id)) if self.config.guild_id else None
        if guild:
            results["guild_ok"] = f"{guild.name} ({guild.id})"
        else:
            results["guild_fail"] = str(self.config.guild_id)

        # Helper: safely fetch a channel
        async def _get_channel(cid: int):
            try:
                ch = await self.fetch_channel(cid)
            except Exception:
                ch = self.get_channel(cid)
            return (
                ch
                if isinstance(
                    ch,
                    (
                        discord.TextChannel,
                        discord.Thread,
                        discord.VoiceChannel,
                        discord.CategoryChannel,
                    ),
                )
                else None
            )

        # Collect candidate fields from Config by suffix
        cfg = self.config
        id_fields = []
        for name, value in vars(cfg).items():
            if not value:
                continue
            if not isinstance(value, (int, str)):
                continue
            try:
                ivalue = int(value)
            except Exception:
                continue

            lname = name.lower()
            if lname.endswith(("_channel_id", "_role_id", "_user_id")):
                id_fields.append((lname, ivalue))

        # Validate channels
        for name, cid in [f for f in id_fields if f[0].endswith("_channel_id")]:
            ch = await _get_channel(cid)
            if ch:
                results["channels_ok"].append(f"{name} <#{cid}>")
            else:
                results["channels_fail"].append(f"{name} {cid}")

        # Validate roles (need guild)
        for name, rid in [f for f in id_fields if f[0].endswith("_role_id")]:
            if guild:
                role = guild.get_role(rid)
                if role:
                    results["roles_ok"].append(f"{name} @{role.name} ({rid})")
                else:
                    results["roles_fail"].append(f"{name} {rid}")
            else:
                results["roles_fail"].append(f"{name} {rid} (no guild)")

        # Validate users
        for name, uid in [f for f in id_fields if f[0].endswith("_user_id")]:
            user = self.get_user(uid)
            if not user:
                try:
                    user = await self.fetch_user(uid)
                except Exception:
                    user = None
            if user:
                results["users_ok"].append(f"{name} {user} ({uid})")
            else:
                results["users_fail"].append(f"{name} {uid}")

        # Log results
        if self.embed_logger:
            fields = {}

            if results["guild_ok"] or results["guild_fail"]:
                fields["Guild"] = results["guild_ok"] or f"Missing {results['guild_fail']}"

            if results["channels_ok"]:
                fields["Channels OK"] = "\n".join(results["channels_ok"][:10]) + (
                    " ..." if len(results["channels_ok"]) > 10 else ""
                )
            if results["channels_fail"]:
                fields["Channels Missing"] = "\n".join(results["channels_fail"])

            if results["roles_ok"]:
                fields["Roles OK"] = "\n".join(results["roles_ok"][:10]) + (
                    " ..." if len(results["roles_ok"]) > 10 else ""
                )
            if results["roles_fail"]:
                fields["Roles Missing"] = "\n".join(results["roles_fail"])

            if results["users_ok"]:
                fields["Users OK"] = "\n".join(results["users_ok"][:10]) + (
                    " ..." if len(results["users_ok"]) > 10 else ""
                )
            if results["users_fail"]:
                fields["Users Missing"] = "\n".join(results["users_fail"])

            # The config check goes into the runtime panel, not its own embed.
            #
            # Listing ten channels and nine roles that are fine is pointless —
            # they are supposed to be fine. The only interesting part is what is
            # missing, and that fits on one line.
            chybi = [
                *results["channels_fail"],
                *results["roles_fail"],
                *results["users_fail"],
            ]
            await self._update_startup_status(
                "Konfigurace ověřena",
                konfigurace=(
                    f"{len(results['channels_ok'])} kanálů · "
                    f"{len(results['roles_ok'])} rolí"
                    + (f"\n⚠️ chybí: {', '.join(chybi[:4])}" if chybi else " · vše sedí")
                ),
            )

        # Also print to console for visibility
        logger.info(f"Config validation: {results}")

    async def _sync_app_commands(self):
        """Sync application commands.

        Single-guild bot: everything is synced to the one guild for INSTANT,
        scoped updates. Any command auto-registered on the global scope (legacy
        cog-method commands) is copied into the guild scope, then the global
        scope is cleared so commands never appear twice or leak into DMs / other
        servers with the usual ~1h propagation delay.
        """
        try:
            gobj = discord.Object(id=self.config.guild_id)
            # Pull globally-registered commands into the guild scope so nothing is lost.
            self.tree.copy_global_to(guild=gobj)
            synced_guild = await self.tree.sync(guild=gobj)
            logger.info(
                f"Synced {len(synced_guild)} guild slash command(s) to {self.config.guild_id}"
            )

            # Clear the global scope (legacy double-registered commands) — guild-only mode.
            cleared_global = True
            try:
                self.tree.clear_commands(guild=None)
                await self.tree.sync()
                logger.info("Cleared global slash command scope (guild-only mode)")
            except Exception as e:
                cleared_global = False
                logger.warning(f"Global scope cleanup failed (non-fatal): {e}")

            await self._update_startup_status(
                "Commands synced",
                level=LogLevel.SUCCESS,
                Commands_Synced=str(len(synced_guild)),
                Global_Scope="🧹 Cleared" if cleared_global else "⚠️ Not cleared",
            )
        except Exception as e:
            logger.exception("Slash command sync failed")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Bot Startup",
                    error=e,
                    context="Slash command sync failed during startup",
                )

    async def on_ready(self):
        """Called when bot is ready"""
        startup_duration = None
        if self.startup_time:
            startup_duration = (_utcnow_naive() - self.startup_time).total_seconds()

        logger.info(f"Logged in as {self.user} ({self.user.id})")

        # Set bot presence
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching, name="for verification requests"
            )
        )

        # Finalize the single self-updating startup status embed: Bot Ready is
        # the last phase update of the same "bot_startup" message (no separate
        # embed). on_ready can fire more than once (reconnects); update_status
        # simply re-edits the same message, so this stays a single embed.
        await self._update_startup_status(
            "Bot ready 🟢",
            level=LogLevel.SUCCESS,
            Startup_Time=f"{startup_duration:.2f}s" if startup_duration else "Unknown",
            Guilds=str(len(self.guilds)),
            Cached_Users=str(len(self.users)),
            Cogs_Loaded=str(len(self.cogs)),
        )

    async def on_guild_join(self, guild: discord.Guild):
        """Called when bot joins a new guild"""
        logger.info(f"Joined guild: {guild.name} ({guild.id}) with {guild.member_count} members")

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Bot Status",
                title="Guild Joined",
                description="Bot joined a new Discord server",
                level=LogLevel.INFO,
                fields={
                    "Guild": guild.name,
                    "Guild ID": str(guild.id),
                    "Members": str(guild.member_count or len(guild.members)),
                    "Owner": (
                        f"{guild.owner.name}#{guild.owner.discriminator}"
                        if guild.owner
                        else "Unknown"
                    ),
                    "Created": guild.created_at.strftime("%Y-%m-%d"),
                    "Features": ", ".join(guild.features[:5]) if guild.features else "None",
                },
            )

    async def on_guild_remove(self, guild: discord.Guild):
        """Called when bot is removed from a guild"""
        logger.info(f"Left guild: {guild.name} ({guild.id})")

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Bot Status",
                title="Guild Left",
                description="Bot was removed from a Discord server",
                level=LogLevel.WARNING,
                fields={
                    "Guild": guild.name,
                    "Guild ID": str(guild.id),
                    "Members": str(guild.member_count or len(guild.members)),
                    "Reason": "Removed/banned from server",
                },
            )

    async def on_error(self, event: str, *args, **kwargs):
        """Global error handler"""
        logger.exception(f"Error in event {event}")

        if self.embed_logger:
            await self.embed_logger.log_error(
                service="Bot Core",
                error=Exception(f"Event error: {event}"),
                context=f"Global error in event {event} - Args: {len(args)}, Kwargs: {len(kwargs)}",
            )

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        """Handle command errors"""
        # Every "!slovo" from people, other bots or web-defined custom commands
        # used to land in the admin log as an error.
        if isinstance(error, commands.CommandNotFound):
            return
        if isinstance(error, commands.CheckFailure | commands.UserInputError):
            with contextlib.suppress(discord.HTTPException):
                await ctx.reply(
                    "❌ Tohle nejde: chybí oprávnění nebo špatné zadání.",
                    mention_author=False,
                    delete_after=20,
                )
            return
        logger.error(f"Command error in {ctx.command}: {error}")

        if self.embed_logger:
            await self.embed_logger.log_error(
                service="Bot Commands",
                error=error,
                context=f"Command error - Command: {ctx.command}, User: {ctx.author.id}, Guild: {ctx.guild.id if ctx.guild else 'DM'}",
            )

    async def close(self):
        """Clean shutdown. Idempotent: SIGTERM and main()'s finally both call
        it, and the second caller just waits for the first run to finish."""
        task = getattr(self, "_shutdown_task", None)
        if task is None:
            task = self._shutdown_task = asyncio.ensure_future(self._shutdown())
        await asyncio.shield(task)

    async def _shutdown(self):
        logger.info("Bot shutting down...")

        if self.embed_logger:
            uptime = None
            if self.startup_time:
                uptime = (_utcnow_naive() - self.startup_time).total_seconds()

            await self.embed_logger.log_custom(
                service="Bot Status",
                title="🔴 Bot Shutting Down",
                description="VSB Discord Bot is shutting down",
                level=LogLevel.WARNING,
                fields={
                    "Bot": (
                        f"{self.user.name}#{self.user.discriminator}" if self.user else "Unknown"
                    ),
                    "Uptime": (
                        f"{uptime:.2f}s ({uptime//3600:.0f}h {(uptime%3600)//60:.0f}m)"
                        if uptime
                        else "Unknown"
                    ),
                    "Guilds Served": str(len(self.guilds)),
                    "Reason": "Graceful shutdown",
                    "Status": "🔴 Offline",
                },
            )

        # Close services
        if self.web_server:
            try:
                await self.web_server.stop()
            except Exception as e:
                logger.error(f"Error stopping web server: {e}")

        # Stop the background loops that talk to Postgres BEFORE the pool is
        # closed underneath them, and give the log sink a last flush so the
        # shutdown lines still reach bot_logs.
        try:
            from bot.services.service_loader import get_moderation

            moderation = get_moderation()
            if moderation and hasattr(moderation, "stop"):
                await moderation.stop()
        except Exception as e:
            logger.error(f"Error stopping moderation loops: {e}")

        try:
            from bot.utils.ai_helper import get_ai_service

            ai_service = get_ai_service()
            if ai_service and hasattr(ai_service, "stop"):
                await ai_service.stop()
        except Exception as e:
            logger.error(f"Error stopping AI service: {e}")

        # Cog unload hooks (health, ip-ban, daily18, task loops…) still need
        # the DB pool and the log sink. BotBase.close() would only run them
        # after both are gone, so remove the cogs here first.
        # Docker gives us 10 s after SIGTERM; one stuck unload hook must not eat
        # all of it. asyncio.wait (unlike wait_for) does not block on a hook
        # that ignores cancellation.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 4.0
        for cog_name in tuple(self.cogs):
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning("Cog unload budget exhausted; skipping %s and the rest", cog_name)
                break
            started = loop.time()
            unload = asyncio.ensure_future(self.remove_cog(cog_name))
            done, _ = await asyncio.wait({unload}, timeout=min(remaining, 2.0))
            took = loop.time() - started
            if not done:
                unload.cancel()
                logger.warning("Cog %s unload timed out after %.1fs", cog_name, took)
            elif unload.exception() is not None:
                logger.error(f"Error unloading cog {cog_name}: {unload.exception()}")
            elif took > 0.5:
                logger.info("Cog %s unloaded in %.1fs", cog_name, took)
        logger.info("Shutdown: cogs unloaded")

        try:
            from bot.utils.background import drain

            await drain(timeout=2.0)
        except Exception as e:
            logger.error(f"Error draining background tasks: {e}")

        try:
            from bot.services.bot_config_service import get_config_service, set_config_service

            cfg_service = get_config_service()
            if cfg_service:
                await cfg_service.stop()
                set_config_service(None)
        except Exception as e:
            logger.error(f"Error stopping bot config service: {e}")

        try:
            from bot.services.bot_log_sink import get_log_sink, set_log_sink

            sink = get_log_sink()
            if sink:
                await sink.stop()
                set_log_sink(None)
        except Exception as e:
            logger.error(f"Error stopping DB log sink: {e}")

        await super().close()

        try:
            await self.db_service.close()
        except Exception as e:
            logger.error(f"Error closing database: {e}")
        logger.info("Shutdown: gateway and database closed")


async def main():
    """Validate configuration, start the bot and shut it down cleanly."""
    config = Config()

    # Validate critical configuration
    missing_config = []
    if not config.bot_token:
        missing_config.append("DISCORD_BOT_TOKEN")
    if not config.db_password:
        missing_config.append("DB_PASSWORD")

    if missing_config:
        logger.error(f"Missing critical configuration: {', '.join(missing_config)}")
        return

    logger.info("=" * 60)
    logger.info("Starting VSB Discord Bot...")
    logger.info(f"Database: {config.db_host}:{config.db_port}/{config.db_name}")
    logger.info(f"Guild ID: {config.guild_id}")
    logger.info(f"Admin Log Channel: {config.admin_log_channel_id}")
    logger.info(f"Welcome Channel: {config.welcome_channel_id}")
    logger.info("=" * 60)

    bot = VSBBot(config)

    # SIGTERM handling. Without it the `finally` below NEVER runs on a regular
    # `docker stop`: the default SIGTERM behaviour is immediate termination of the
    # process by the kernel, so `VSBBot.close()` (shutdown embed, final flush of
    # `BotLogSink`, stopping services, closing the DB pool) is skipped entirely.
    # Every container restart (e.g. an image update) would then lose the last
    # batch of logs (up to 50 lines or 2 s) and the shutdown notice.
    #
    # `add_signal_handler` does not exist for SIGTERM on Windows — hence the
    # try/except, so local development does not crash. The container runs Linux,
    # where it works.
    loop = asyncio.get_running_loop()

    def _request_stop(signame: str) -> None:
        logger.info("Přijat %s — ukončuji se korektně…", signame)
        spawn(bot.close(), name="signal-close")

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop, sig.name)
        except (NotImplementedError, AttributeError, RuntimeError):
            logger.debug("Obsluha %s není na téhle platformě dostupná", sig)

    try:
        await bot.start(config.bot_token)
    except KeyboardInterrupt:
        logger.info("Received keyboard interrupt - shutting down gracefully...")
    except Exception as e:
        logger.error(f"Bot crashed with error: {e}")
        logger.exception("Bot crash traceback:")
    finally:
        # Also when SIGTERM already started close(): bot.start() returns as
        # soon as the gateway drops, and asyncio.run() would cancel the rest.
        await bot.close()
        logger.info("Bot shutdown complete")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Shutdown requested via keyboard interrupt")
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        logger.exception("Fatal error traceback:")
    finally:
        logger.info("Application terminated")
