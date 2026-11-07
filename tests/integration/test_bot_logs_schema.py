"""
Integration tests for the ``bot_logs`` schema (incident 2026-07-28, silent log loss).

What happened
-------------
The ``bot_logs`` table already existed in the database with the old schema.
Production ``BotLogsQueries.ensure_schema`` is built on ``CREATE TABLE IF NOT
EXISTS``, so it was **silently skipped** and the schema stayed old.
``insert_batch`` then wrote to the ``source`` column, which does not exist in
the old table, and ``BotLogSink.flush()`` has the contract "on any error drop the
batch, never retry", so logs just vanished silently. Nothing crashed, nothing
complained.

The legacy DDL below **is not a guess**: it was read from the production table
``bot_logs_legacy_20260728`` in the production database
via ``\\d`` on 2026-08-02.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.database.queries.bot_logs_queries import BotLogsQueries
from bot.services.bot_log_sink import BotLogSink

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


# Exact schema of the production table before the fix (see the module docstring).
# Key differences from today's schema:
#   * the ``source`` and ``repeat_count`` columns are missing; insert_batch needs them,
#   * ``bot_name`` is NOT NULL without a default; even if the insert matched the
#     other columns, it would fail on this one,
#   * ``meta`` is nullable without a default, ``level`` is varchar(10) without a CHECK.
# The indexes carry the names today's ensure_schema wants to create, so their
# ``CREATE INDEX IF NOT EXISTS`` is silently skipped as well.
LEGACY_BOT_LOGS_DDL = """
CREATE TABLE bot_logs (
    id         BIGSERIAL PRIMARY KEY,
    bot_name   VARCHAR(64)  NOT NULL,
    guild_id   BIGINT,
    channel_id BIGINT,
    user_id    BIGINT,
    level      VARCHAR(10)  NOT NULL,
    message    TEXT         NOT NULL,
    meta       JSONB,
    created_at TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX bot_logs_created_idx ON bot_logs (created_at DESC);
CREATE INDEX bot_logs_level_idx   ON bot_logs (level, created_at DESC);
"""


async def _columns(pool) -> set[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='bot_logs'"
        )
    return {r["column_name"] for r in rows}


def _sample_row() -> tuple[datetime, str, str, str, str, int]:
    return (
        datetime.now(UTC),
        "INFO",
        "tests.integration.bot_logs",
        "integrační kontrola zápisu",
        json.dumps({"probe": True}),
        1,
    )


def _record(message: str) -> logging.LogRecord:
    """A LogRecord the sink does not filter out (must not come from _SELF_LOGGERS)."""
    return logging.LogRecord(
        name="tests.integration.bot_logs_producer",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=None,
    )


# --------------------------------------------------------------------------- #
# 1) Control run on a clean database: proves the measuring apparatus works.
# --------------------------------------------------------------------------- #


async def test_ensure_schema_on_empty_db_allows_insert(pg_pool, clean_db):
    await BotLogsQueries.ensure_schema(pg_pool)

    assert {"created_at", "source", "message", "repeat_count"} <= await _columns(pg_pool)

    row_id = await BotLogsQueries.insert_batch(pg_pool, [_sample_row()])
    assert row_id is not None
    assert await BotLogsQueries.count(pg_pool) == 1


async def test_sink_flush_writes_batch_on_fresh_schema(pg_pool, clean_db):
    """Control counterpart to the silent drop: here the write MUST happen."""
    await BotLogsQueries.ensure_schema(pg_pool)

    sink = BotLogSink(lambda: pg_pool, level=logging.INFO)
    sink.handler.emit(_record("řádek, který má skončit v databázi"))
    await sink.flush()

    assert sink.last_error is None
    assert sink.handler.written == 1
    assert sink.handler.dropped == 0
    assert await BotLogsQueries.count(pg_pool) == 1


# --------------------------------------------------------------------------- #
# 2) Incident reproduction: the legacy table under today's code.
# --------------------------------------------------------------------------- #


async def test_legacy_table_survives_ensure_schema_unrepaired(pg_pool, clean_db):
    """Evidence that the problem is in the schema, not in Python.

    This test *passes* and documents reality: ``ensure_schema`` does not migrate
    the legacy table at all, because ``CREATE TABLE IF NOT EXISTS`` does not
    touch an existing table.
    """
    async with pg_pool.acquire() as conn:
        await conn.execute(LEGACY_BOT_LOGS_DDL)

    await BotLogsQueries.ensure_schema(pg_pool)

    cols = await _columns(pg_pool)
    assert "source" not in cols, "ensure_schema nečekaně tabulku opravila - zruš tenhle test"
    assert "bot_name" in cols


@pytest.mark.xfail(
    strict=True,
    reason=(
        "ZNÁMÁ DÍRA: BotLogsQueries.ensure_schema neumí migrovat existující "
        "legacy bot_logs (CREATE TABLE IF NOT EXISTS ji přeskočí), takže zápis "
        "selže na chybějícím sloupci 'source'. V produkci se to 2026-07-28 "
        "řešilo ručním přejmenováním na bot_logs_legacy_20260728. Až kód dostane "
        "skutečnou migraci, tenhle xfail zmizí (strict=True to vynutí)."
    ),
)
async def test_ensure_schema_repairs_legacy_bot_logs(pg_pool, clean_db):
    async with pg_pool.acquire() as conn:
        await conn.execute(LEGACY_BOT_LOGS_DDL)

    await BotLogsQueries.ensure_schema(pg_pool)

    row_id = await BotLogsQueries.insert_batch(pg_pool, [_sample_row()])
    assert row_id is not None
    assert await BotLogsQueries.count(pg_pool) == 1


@pytest.mark.xfail(
    strict=True,
    reason=(
        "ZNÁMÁ DÍRA (druhá polovina téhož incidentu): nad legacy schématem "
        "BotLogSink.flush() dávku podle kontraktu 'drop, never retry' tiše "
        "zahodí - logy mizí a nikde to nekřičí. Test to měří přes "
        "handler.dropped/written, ne přes výjimku, protože žádná neuteče."
    ),
)
async def test_sink_flush_does_not_silently_drop_on_legacy_schema(pg_pool, clean_db):
    async with pg_pool.acquire() as conn:
        await conn.execute(LEGACY_BOT_LOGS_DDL)

    await BotLogsQueries.ensure_schema(pg_pool)

    sink = BotLogSink(lambda: pg_pool, level=logging.INFO)
    sink.handler.emit(_record("tenhle řádek se v produkci ztratil"))
    assert sink.handler.pending == 1

    await sink.flush()

    # This is the crux: the sink does not raise, it only increments 'dropped'.
    assert sink.last_error is None, f"sink zahodil dávku: {sink.last_error}"
    assert sink.handler.dropped == 0
    assert sink.handler.written == 1
    assert await BotLogsQueries.count(pg_pool) == 1
