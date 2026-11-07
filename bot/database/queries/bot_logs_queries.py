# bot/database/queries/bot_logs_queries.py
#
# Persistence for the `bot_logs` table — the DB half of the bot <-> web logging
# contract (docs/2026-07-28-db-kontrakt-web.md, section 1).
#
# The bot writes here through an asynchronous logging.Handler (see
# bot/services/bot_log_sink.py); the web only ever reads. Everything in this
# module tolerates ``pool is None`` and NEVER logs through the standard logging
# machinery on the write path — a failure to store a log line must not be able
# to produce another log line that would be stored (infinite loop).
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import asyncpg

# Careful: this logger is in `_SELF_LOGGERS` in bot_log_sink.py, so its records
# are not written to `bot_logs` — which is exactly right when reporting that
# writing to `bot_logs` does not work. It goes to stdout and to the file.
logger = logging.getLogger(__name__)

# Levels accepted by the CHECK constraint. Anything else is coerced to INFO by
# the handler before it ever reaches the database.
ALLOWED_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

# Retention (contract): everything 30 days, ERROR/CRITICAL 90 days.
RETENTION_DAYS_DEFAULT = 30
RETENTION_DAYS_ERRORS = 90


def parse_delete_count(status: str | None) -> int:
    """
    Parse asyncpg's command status ("DELETE 42") into an int. Pure helper so the
    chunked cleanup loop can be reasoned about (and tested) without a database.
    Anything unparseable counts as 0, which stops the chunk loop safely.
    """
    if not status:
        return 0
    parts = str(status).split()
    if len(parts) < 2:
        return 0
    try:
        return int(parts[-1])
    except (TypeError, ValueError):
        return 0


class BotLogsQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the bot_logs table + indexes. Idempotent, no-op without a pool."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_logs (
                id           BIGSERIAL PRIMARY KEY,
                created_at   timestamptz NOT NULL DEFAULT now(),
                level        text NOT NULL CHECK (level IN
                                 ('DEBUG','INFO','WARNING','ERROR','CRITICAL')),
                source       text NOT NULL,
                message      text NOT NULL,
                meta         jsonb NOT NULL DEFAULT '{}',
                repeat_count int  NOT NULL DEFAULT 1
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS bot_logs_created_idx ON bot_logs (created_at DESC);"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS bot_logs_level_idx "
                "ON bot_logs (level, created_at DESC);"
            )
            await BotLogsQueries._warn_on_schema_drift(conn)

    # Columns without which `insert_batch` fails.
    _REQUIRED_COLUMNS = ("created_at", "level", "source", "message", "meta", "repeat_count")

    @staticmethod
    async def _warn_on_schema_drift(conn) -> None:
        """Shout when `bot_logs` exists but lacks the columns we expect.

        ``CREATE TABLE IF NOT EXISTS`` is idempotent but **not convergent**: when
        the table exists with a different schema it is silently skipped and nobody
        finds out. That is exactly how logs were lost in July 2026 — the database
        held an old `bot_logs` (with `bot_name`/`message` columns and without
        `source` and `repeat_count`), writes failed on the missing column and
        `BotLogSink`, per its "drop, never retry" contract, silently discarded them.
        It took a while before anyone noticed, because the message about the
        missing log is exactly what is missing.

        Here the silent loss becomes a loud error. The table is **deliberately not
        renamed or migrated automatically** — reshuffling a production table at
        startup is exactly the kind of clever automation that causes the next
        incident. The fix is manual and is described in the message.
        """
        try:
            rows = await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'bot_logs'"
            )
            present = {r["column_name"] for r in rows}
            missing = [c for c in BotLogsQueries._REQUIRED_COLUMNS if c not in present]
            if missing:
                logger.critical(
                    "[bot_logs] Tabulka existuje se starým schématem — chybí %s. "
                    "Zápis logů do databáze NEBUDE fungovat a web neuvidí nic. "
                    "Oprava: přejmenuj starou tabulku "
                    "(ALTER TABLE bot_logs RENAME TO bot_logs_legacy_<datum>) "
                    "a restartuj bota, který si založí novou.",
                    ", ".join(missing),
                )
        except Exception as e:
            # Diagnostics must not crash the bot's startup.
            logger.debug("[bot_logs] kontrolu schématu se nepodařilo provést: %s", e)

    @staticmethod
    async def insert_batch(
        pool: asyncpg.Pool | None,
        rows: list[tuple[datetime, str, str, str, str, int]],
    ) -> int | None:
        """
        Insert a batch of log rows in ONE statement.

        ``rows`` is a list of ``(created_at, level, source, message, meta_json,
        repeat_count)`` tuples where ``meta_json`` is already-serialised JSON.

        Returns the id of the newest inserted row (used by the handler to keep
        collapsing later repeats of the same line into it), or None when there
        was nothing to write / no pool. Raises on DB errors — the caller (the
        log sink) is responsible for swallowing them and dropping the batch.
        """
        if pool is None or not rows:
            return None
        created = [r[0] for r in rows]
        levels = [r[1] for r in rows]
        sources = [r[2] for r in rows]
        messages = [r[3] for r in rows]
        metas = [r[4] for r in rows]
        repeats = [int(r[5]) for r in rows]
        async with pool.acquire() as conn:
            result = await conn.fetch(
                """
                INSERT INTO bot_logs (created_at, level, source, message, meta, repeat_count)
                SELECT t.created_at, t.level, t.source, t.message, t.meta::jsonb, t.repeat_count
                FROM unnest($1::timestamptz[], $2::text[], $3::text[], $4::text[],
                            $5::text[], $6::int[])
                     AS t(created_at, level, source, message, meta, repeat_count)
                RETURNING id
                """,
                created,
                levels,
                sources,
                messages,
                metas,
                repeats,
            )
        if not result:
            return None
        # BIGSERIAL is monotonic within a batch, so the newest row is the max id.
        return max(int(r["id"]) for r in result)

    @staticmethod
    async def bump_repeat(pool: asyncpg.Pool | None, row_id: int, amount: int) -> None:
        """Fold N further repeats into an already-written row. Raises on DB errors."""
        if pool is None or not row_id or amount <= 0:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE bot_logs SET repeat_count = repeat_count + $2 WHERE id = $1",
                int(row_id),
                int(amount),
            )

    @staticmethod
    async def cleanup(
        pool: asyncpg.Pool | None,
        *,
        default_days: int = RETENTION_DAYS_DEFAULT,
        error_days: int = RETENTION_DAYS_ERRORS,
        chunk: int = 5000,
        max_chunks: int = 200,
    ) -> int:
        """
        Delete expired rows: non-error lines older than ``default_days``, and
        ERROR/CRITICAL older than ``error_days``.

        Deletes in bounded chunks so a first run on a large table cannot hold a
        long lock on the hot logging path. Returns the number of deleted rows.
        """
        if pool is None:
            return 0
        deleted = 0
        async with pool.acquire() as conn:
            for level_filter, days in (
                ("level NOT IN ('ERROR','CRITICAL')", int(default_days)),
                ("level IN ('ERROR','CRITICAL')", int(error_days)),
            ):
                for _ in range(max_chunks):
                    status = await conn.execute(
                        f"""
                        WITH doomed AS (
                            SELECT ctid FROM bot_logs
                            WHERE {level_filter}
                              AND created_at < now() - ($1 || ' days')::interval
                            LIMIT $2
                        )
                        DELETE FROM bot_logs
                        WHERE ctid IN (SELECT ctid FROM doomed)
                        """,
                        str(days),
                        int(chunk),
                    )
                    removed = parse_delete_count(status)
                    deleted += removed
                    if removed < chunk:
                        break
        return deleted

    @staticmethod
    async def count(pool: asyncpg.Pool | None) -> int:
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT count(*) AS c FROM bot_logs")
        return int(row["c"]) if row else 0

    @staticmethod
    async def recent(
        pool: asyncpg.Pool | None, *, limit: int = 50, level: str | None = None
    ) -> list[dict[str, Any]]:
        """Read helper for bot-side diagnostics (/diag). The web has its own reader."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            if level:
                rows = await conn.fetch(
                    "SELECT * FROM bot_logs WHERE level = $1 ORDER BY created_at DESC LIMIT $2",
                    str(level).upper(),
                    int(limit),
                )
            else:
                rows = await conn.fetch(
                    "SELECT * FROM bot_logs ORDER BY created_at DESC LIMIT $1", int(limit)
                )
        return [dict(r) for r in rows]
