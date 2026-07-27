"""
bot/utils/logging_config.py
Logging configuration.

Sinks, in the order they are attached:

  1. stdout + ``bot.log``          — set up at import time by ``setup_logging``
  2. Discord log threads           — EmbedLogger (``log_threads``), attached
                                     after login; unchanged by the DB sink
  3. Postgres ``bot_logs``         — :class:`bot.services.bot_log_sink.DBLogHandler`,
                                     attached by ``BotLogSink.setup()`` once the
                                     database pool exists (see
                                     ``attach_db_log_handler`` below)

The DB handler is attached to the ROOT logger, so every module's records reach
it without any call-site change. It is deliberately attached late: before the
pool exists there is nowhere to write, and the handler drops rather than blocks.
"""

import logging
import sys

# The DB handler currently attached to the root logger (at most one).
_db_handler: logging.Handler | None = None


def setup_logging():
    """Setup logging configuration"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler("bot.log")],
    )

    # Set specific loggers
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("asyncpg").setLevel(logging.WARNING)


def attach_db_log_handler(handler: logging.Handler) -> None:
    """
    Attach the Postgres log sink to the root logger (idempotent).

    Any previously attached DB handler is removed first so a service restart /
    reconnect cannot end up writing every line twice.
    """
    global _db_handler
    root = logging.getLogger()
    if _db_handler is not None and _db_handler is not handler:
        detach_db_log_handler(_db_handler)
    if handler not in root.handlers:
        root.addHandler(handler)
    _db_handler = handler


def detach_db_log_handler(handler: logging.Handler | None = None) -> None:
    """Remove the Postgres log sink from the root logger (safe to call twice)."""
    global _db_handler
    target = handler or _db_handler
    if target is None:
        return
    root = logging.getLogger()
    if target in root.handlers:
        root.removeHandler(target)
    if target is _db_handler:
        _db_handler = None


def get_db_log_handler() -> logging.Handler | None:
    """The currently attached DB log handler, if any (diagnostics)."""
    return _db_handler
