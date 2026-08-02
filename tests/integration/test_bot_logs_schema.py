"""
Integrační testy schématu ``bot_logs`` (incident 2026-07-28, tichá ztráta logů).

Co se stalo
-----------
Tabulka ``bot_logs`` už v databázi existovala se starým schématem. Produkční
``BotLogsQueries.ensure_schema`` je postavená na ``CREATE TABLE IF NOT
EXISTS``, takže se **tiše přeskočila** a schéma zůstalo staré.
``insert_batch`` pak psal do sloupce ``source``, který ve staré tabulce
neexistuje, a ``BotLogSink.flush()`` má kontrakt "při jakékoli chybě dávku zahoď,
nikdy neopakuj" - takže se logy jen mlčky ztrácely. Nic nespadlo, nic nekřičelo.

Legacy DDL níže **není odhad**: je odečtené z produkční tabulky
``bot_logs_legacy_20260728`` na HomePL (``shared-postgres``, databáze ``db``)
přes ``\\d`` dne 2026-08-02.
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

from bot.database.queries.bot_logs_queries import BotLogsQueries  # noqa: E402
from bot.services.bot_log_sink import BotLogSink  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


# Přesné schéma produkční tabulky před opravou (viz docstring modulu).
# Klíčové rozdíly proti dnešnímu schématu:
#   * chybí sloupce ``source`` a ``repeat_count`` - insert_batch je vyžaduje,
#   * ``bot_name`` je NOT NULL bez defaultu - i kdyby se insert trefil do
#     ostatních sloupců, spadl by na něm,
#   * ``meta`` je nullable bez defaultu, ``level`` je varchar(10) bez CHECKu.
# Indexy nesou jména, která dnešní ensure_schema chce vytvořit - jejich
# ``CREATE INDEX IF NOT EXISTS`` se proto taky tiše přeskočí.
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
    """LogRecord, který sink neodfiltruje (nesmí pocházet ze _SELF_LOGGERS)."""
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
# 1) Kontrolní běh na čisté databázi - dokazuje, že měřicí aparát funguje.
# --------------------------------------------------------------------------- #


async def test_ensure_schema_on_empty_db_allows_insert(pg_pool, clean_db):
    await BotLogsQueries.ensure_schema(pg_pool)

    assert {"created_at", "source", "message", "repeat_count"} <= await _columns(pg_pool)

    row_id = await BotLogsQueries.insert_batch(pg_pool, [_sample_row()])
    assert row_id is not None
    assert await BotLogsQueries.count(pg_pool) == 1


async def test_sink_flush_writes_batch_on_fresh_schema(pg_pool, clean_db):
    """Kontrolní protějšek k tichému zahození - tady se zapsat MUSÍ."""
    await BotLogsQueries.ensure_schema(pg_pool)

    sink = BotLogSink(lambda: pg_pool, level=logging.INFO)
    sink.handler.emit(_record("řádek, který má skončit v databázi"))
    await sink.flush()

    assert sink.last_error is None
    assert sink.handler.written == 1
    assert sink.handler.dropped == 0
    assert await BotLogsQueries.count(pg_pool) == 1


# --------------------------------------------------------------------------- #
# 2) Reprodukce incidentu - legacy tabulka pod dnešním kódem.
# --------------------------------------------------------------------------- #


async def test_legacy_table_survives_ensure_schema_unrepaired(pg_pool, clean_db):
    """Doklad, že problém je ve schématu, ne v Pythonu.

    Tenhle test *prochází* a je tu jako popis reality: ``ensure_schema`` legacy
    tabulku nijak nemigruje, protože ``CREATE TABLE IF NOT EXISTS`` na existující
    tabulku nesahá.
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

    # Tohle je jádro věci: sink nevyhodí výjimku, jen si přičte 'dropped'.
    assert sink.last_error is None, f"sink zahodil dávku: {sink.last_error}"
    assert sink.handler.dropped == 0
    assert sink.handler.written == 1
    assert await BotLogsQueries.count(pg_pool) == 1
