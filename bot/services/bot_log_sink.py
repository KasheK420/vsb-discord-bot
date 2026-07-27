"""
bot/services/bot_log_sink.py

Parallel DB sink for the standard ``logging`` output (contract section 1,
docs/2026-07-28-db-kontrakt-web.md). The Discord log threads (EmbedLogger /
``log_threads``) stay exactly as they are — this is an ADDITIONAL sink so the
web can read the same stream out of Postgres.

Design constraints, in order of importance:

1. **Logging must never take the bot down.** ``emit`` only appends to an
   in-memory buffer under a plain lock; it performs no I/O, never awaits, and
   swallows everything. If the database is gone the buffered rows are simply
   DROPPED (bounded buffer, oldest first).
2. **The sink must never log its own failures into itself.** Records coming
   from this module (or from the bot_logs query module) are ignored by the
   handler, and the "database write failed" warning is additionally rate
   limited, so a broken database cannot turn into a log storm.
3. **Cheap under load.** Consecutive identical ``(level, source, message)``
   lines inside a 60 s window collapse into ``repeat_count`` instead of new
   rows — purely from handler memory, never a SELECT. The collapse survives a
   flush: the id of the last written row is remembered, and further repeats are
   folded into it with a single UPDATE.

Flush policy: whichever comes first — 50 buffered rows or 2 seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime

from ..database.queries.bot_logs_queries import BotLogsQueries

logger = logging.getLogger(__name__)

# Modules whose records must never reach the database sink (loop protection).
_SELF_LOGGERS = (
    __name__,
    "bot.database.queries.bot_logs_queries",
)

# Flush policy (contract): <= 50 rows or <= 2 seconds.
BATCH_SIZE = 50
FLUSH_INTERVAL_S = 2.0
POLL_INTERVAL_S = 0.25
# Duplicate collapse window.
COLLAPSE_WINDOW_S = 60.0
# Hard ceiling on buffered rows; older rows are dropped when the DB is down.
MAX_BUFFER = 2000
# How often the "cannot write logs" warning may be emitted (to stdout/file only).
FAILURE_WARN_INTERVAL_S = 300.0
# Daily retention sweep.
CLEANUP_INTERVAL_S = 24 * 3600
CLEANUP_FIRST_DELAY_S = 300


def level_name(levelno: int) -> str:
    """
    Map a numeric logging level onto one of the five names the ``bot_logs``
    CHECK constraint accepts. Pure helper (unit-testable).
    """
    if levelno >= logging.CRITICAL:
        return "CRITICAL"
    if levelno >= logging.ERROR:
        return "ERROR"
    if levelno >= logging.WARNING:
        return "WARNING"
    if levelno >= logging.INFO:
        return "INFO"
    return "DEBUG"


class _Pending:
    """One buffered row (possibly standing for several collapsed repeats)."""

    __slots__ = ("created_at", "first_ts", "level", "message", "meta", "repeat_count", "source")

    def __init__(
        self,
        created_at: datetime,
        level: str,
        source: str,
        message: str,
        meta: str,
        first_ts: float,
    ) -> None:
        self.created_at = created_at
        self.level = level
        self.source = source
        self.message = message
        self.meta = meta
        self.repeat_count = 1
        self.first_ts = first_ts

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.level, self.source, self.message)

    def as_row(self) -> tuple[datetime, str, str, str, str, int]:
        return (
            self.created_at,
            self.level,
            self.source,
            self.message,
            self.meta,
            self.repeat_count,
        )


class DBLogHandler(logging.Handler):
    """
    ``logging.Handler`` that buffers records for :class:`BotLogSink`.

    ``emit`` is deliberately dumb: format, collapse, append, return. It may be
    called from any thread (discord.py, aiohttp, asyncpg) and from inside the
    event loop, so it must not block and must not raise.
    """

    def __init__(self, level: int = logging.INFO, max_buffer: int = MAX_BUFFER) -> None:
        super().__init__(level)
        self._lock_buf = threading.Lock()
        self._buffer: list[_Pending] = []
        self._max_buffer = max_buffer
        self._local = threading.local()
        # Collapse state that survives a flush.
        self._last_key: tuple[str, str, str] | None = None
        self._last_first_ts: float = 0.0
        self._last_row_id: int | None = None
        self._carry: int = 0
        self._carry_since: float = 0.0
        # Diagnostics (exposed via /diag).
        self.dropped = 0
        self.written = 0
        self.collapsed = 0

    # -- record intake ----------------------------------------------------- #

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if record.name in _SELF_LOGGERS or any(
                record.name.startswith(m + ".") for m in _SELF_LOGGERS
            ):
                return
            if getattr(record, "no_db", False):
                return
            if getattr(self._local, "busy", False):
                return
            self._local.busy = True
            try:
                self._append(record)
            finally:
                self._local.busy = False
        except Exception:
            # Absolutely nothing may escape a logging handler.
            with contextlib.suppress(Exception):
                self.dropped += 1

    def _append(self, record: logging.LogRecord) -> None:
        level = level_name(record.levelno)
        source = record.name or "root"
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        if record.exc_info:
            try:
                trace = logging.Formatter().formatException(record.exc_info)
                message = f"{message}\n{trace[-2000:]}"
            except Exception:
                pass
        message = message[:8000]

        meta = {
            "module": getattr(record, "module", None),
            "func": getattr(record, "funcName", None),
            "line": getattr(record, "lineno", None),
            "thread": getattr(record, "threadName", None),
        }
        try:
            meta_json = json.dumps(meta, ensure_ascii=False, default=str)
        except Exception:
            meta_json = "{}"

        now = time.monotonic()
        with self._lock_buf:
            # 1) collapse into the tail of the buffer
            if self._buffer:
                tail = self._buffer[-1]
                if (
                    tail.key == (level, source, message)
                    and now - tail.first_ts <= COLLAPSE_WINDOW_S
                ):
                    tail.repeat_count += 1
                    self.collapsed += 1
                    return
            # 2) collapse into the row we wrote last (buffer already flushed)
            elif (
                self._last_key == (level, source, message)
                and self._last_row_id is not None
                and now - self._last_first_ts <= COLLAPSE_WINDOW_S
            ):
                if self._carry == 0:
                    self._carry_since = now
                self._carry += 1
                self.collapsed += 1
                return

            if len(self._buffer) >= self._max_buffer:
                # Database is unreachable / too slow: drop the OLDEST rows so
                # the newest (most relevant) ones survive.
                drop = len(self._buffer) - self._max_buffer + 1
                del self._buffer[:drop]
                self.dropped += drop
            self._buffer.append(_Pending(datetime.now(UTC), level, source, message, meta_json, now))

    # -- sink side --------------------------------------------------------- #

    def take(self) -> tuple[list[_Pending], int, int | None]:
        """Atomically drain the buffer and the pending repeat-carry."""
        with self._lock_buf:
            entries, self._buffer = self._buffer, []
            carry, self._carry = self._carry, 0
            self._carry_since = 0.0
            return entries, carry, self._last_row_id

    def note_written(self, entries: list[_Pending], last_row_id: int | None) -> None:
        """Remember the last written row so later repeats can fold into it."""
        with self._lock_buf:
            self.written += sum(e.repeat_count for e in entries)
            if entries and last_row_id is not None:
                tail = entries[-1]
                self._last_key = tail.key
                self._last_first_ts = tail.first_ts
                self._last_row_id = last_row_id

    def note_dropped(self, entries: list[_Pending]) -> None:
        with self._lock_buf:
            self.dropped += sum(e.repeat_count for e in entries)
            # The row we would have folded into is gone / unknown now.
            self._last_key = None
            self._last_row_id = None

    def should_flush(self, now: float | None = None) -> bool:
        """True when the batch-size or the age threshold is reached."""
        now = time.monotonic() if now is None else now
        with self._lock_buf:
            if (
                self._carry > 0
                and self._last_row_id is not None
                and (now - self._carry_since) >= FLUSH_INTERVAL_S
            ):
                return True
            if not self._buffer:
                return False
            if len(self._buffer) >= BATCH_SIZE:
                return True
            return (now - self._buffer[0].first_ts) >= FLUSH_INTERVAL_S

    @property
    def pending(self) -> int:
        with self._lock_buf:
            return len(self._buffer)


class BotLogSink:
    """
    Owns the :class:`DBLogHandler`, its flush loop and the daily retention
    sweep. Created and started from ``service_loader`` once the DB pool exists.
    """

    def __init__(self, pool_provider, *, level: int | None = None) -> None:
        # ``pool_provider`` is a zero-arg callable returning the current asyncpg
        # pool (or None). Passing a callable instead of the pool itself means a
        # pool recreated after an outage is picked up automatically.
        self._pool_provider = pool_provider
        if level is None:
            level = logging.getLevelName(os.getenv("BOT_LOGS_DB_LEVEL", "INFO").upper())
            if not isinstance(level, int):
                level = logging.INFO
        self.handler = DBLogHandler(level=level)
        self._flush_task: asyncio.Task | None = None
        self._cleanup_task: asyncio.Task | None = None
        self._last_failure_warn = 0.0
        self._attached = False
        self.last_error: str | None = None
        self.cleanup_deleted = 0

    # -- lifecycle --------------------------------------------------------- #

    async def setup(self) -> None:
        """Create the table, attach the handler to the root logger, start loops."""
        pool = self._pool_provider()
        await BotLogsQueries.ensure_schema(pool)
        from ..utils.logging_config import attach_db_log_handler

        attach_db_log_handler(self.handler)
        self._attached = True
        if self._flush_task is None:
            self._flush_task = asyncio.create_task(self._flush_loop(), name="bot-logs-flush")
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="bot-logs-cleanup")
        logger.info(
            "[BotLogSink] DB log sink ready (batch=%d, flush=%.1fs, level=%s)",
            BATCH_SIZE,
            FLUSH_INTERVAL_S,
            logging.getLevelName(self.handler.level),
        )

    async def stop(self) -> None:
        """Detach the handler and flush whatever is still buffered."""
        if self._attached:
            from ..utils.logging_config import detach_db_log_handler

            detach_db_log_handler(self.handler)
            self._attached = False
        for task in (self._flush_task, self._cleanup_task):
            if task:
                task.cancel()
        self._flush_task = None
        self._cleanup_task = None
        await self.flush()

    # -- loops ------------------------------------------------------------- #

    async def _flush_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(POLL_INTERVAL_S)
                if self.handler.should_flush():
                    await self.flush()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # pragma: no cover - defensive
                self._warn_failure(e)
                await asyncio.sleep(FLUSH_INTERVAL_S)

    async def _cleanup_loop(self) -> None:
        await asyncio.sleep(CLEANUP_FIRST_DELAY_S)
        while True:
            try:
                deleted = await BotLogsQueries.cleanup(self._pool_provider())
                self.cleanup_deleted += deleted
                if deleted:
                    logger.info("[BotLogSink] retention sweep removed %d rows", deleted)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._warn_failure(e)
            try:
                await asyncio.sleep(CLEANUP_INTERVAL_S)
            except asyncio.CancelledError:
                raise

    # -- write ------------------------------------------------------------- #

    async def flush(self) -> None:
        """
        Write one batch. On ANY database problem the batch is dropped (never
        retried, never re-logged into the same table) — the console/file
        handlers still have the lines.
        """
        entries, carry, last_row_id = self.handler.take()
        if not entries and not carry:
            return
        pool = self._pool_provider()
        if pool is None:
            self.handler.note_dropped(entries)
            return
        try:
            if carry and last_row_id is not None:
                await BotLogsQueries.bump_repeat(pool, last_row_id, carry)
                carry = 0
            if entries:
                new_id = await BotLogsQueries.insert_batch(pool, [e.as_row() for e in entries])
                self.handler.note_written(entries, new_id)
            self.last_error = None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # Contract: drop, never retry. A lost carry is simply forgotten —
            # re-queueing it could keep a broken batch alive forever.
            self.handler.note_dropped(entries)
            self.last_error = str(e)[:200]
            self._warn_failure(e)

    def _warn_failure(self, exc: Exception) -> None:
        """
        Report a sink failure at most once per FAILURE_WARN_INTERVAL_S — and via
        THIS module's logger, which the handler ignores, so the warning can
        never end up in bot_logs and cause another failure.
        """
        now = time.monotonic()
        if now - self._last_failure_warn < FAILURE_WARN_INTERVAL_S:
            return
        self._last_failure_warn = now
        logger.warning("[BotLogSink] dropping log batch, DB sink failed: %s", exc)

    # -- diagnostics ------------------------------------------------------- #

    def stats(self) -> dict:
        return {
            "attached": self._attached,
            "pending": self.handler.pending,
            "written": self.handler.written,
            "dropped": self.handler.dropped,
            "collapsed": self.handler.collapsed,
            "cleanup_deleted": self.cleanup_deleted,
            "last_error": self.last_error,
        }


# Module-level singleton so cogs (/diag) can reach the sink without plumbing.
_sink: BotLogSink | None = None


def set_log_sink(sink: BotLogSink | None) -> None:
    global _sink
    _sink = sink


def get_log_sink() -> BotLogSink | None:
    return _sink
