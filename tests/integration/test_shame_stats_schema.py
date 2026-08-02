"""
Integrační testy schématu ``shame_stats`` (incident 2026-07-28, moderace padala
u neověřených uživatelů).

Co se stalo
-----------
Legacy schéma navěsilo ``shame_stats.user_id`` cizím klíčem na ``users(id)``
(``ON DELETE CASCADE``). Tabulka už existovala, takže ``CREATE TABLE IF NOT
EXISTS`` v ``ShameQueries.ensure_schema`` se přeskočil a omezení tiše přežilo.
Důsledek: ``add_event`` selhal na ``ForeignKeyViolationError`` u každého, kdo
není ověřený přes VŠB SSO - tedy přesně u těch uživatelů, kvůli kterým moderace
existuje.

Oprava už v kódu je (``ALTER TABLE shame_stats DROP CONSTRAINT IF EXISTS
shame_stats_user_id_fkey``). Tyhle testy jsou **regresní zámek** - kdyby ten
řádek někdo při úklidu smazal, spadne to tady, ne v produkci.

Legacy DDL odpovídá produkční tabulce (``\\d shame_stats`` / ``\\d users`` na
HomePL, databáze ``db``, 2026-08-02) doplněné o cizí klíč, který byl při opravě
odstraněn. Automatické jméno constraintu ``shame_stats_user_id_fkey`` je přesně
to, na které ``ensure_schema`` míří.
"""

from __future__ import annotations

import os
import sys

import asyncpg
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.database.queries.shame_queries import ShameQueries  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# Neověřený uživatel: v `users` schválně NENÍ.
UNVERIFIED_USER_ID = 286560250578862080
MODERATOR_ID = 111111111111111111

LEGACY_USERS_DDL = """
CREATE TABLE users (
    id           BIGINT PRIMARY KEY,
    login        VARCHAR(10) NOT NULL UNIQUE,
    activity     SMALLINT DEFAULT 0,
    type         SMALLINT NOT NULL,
    verification VARCHAR(12) NOT NULL,
    real_name    VARCHAR(150),
    attributes   JSONB,
    verified_at  TIMESTAMP,
    created_at   TIMESTAMP DEFAULT now(),
    updated_at   TIMESTAMP DEFAULT now()
);
"""

LEGACY_SHAME_STATS_DDL = """
CREATE TABLE shame_stats (
    user_id       BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    warnings      INT NOT NULL DEFAULT 0,
    kicks         INT NOT NULL DEFAULT 0,
    bans          INT NOT NULL DEFAULT 0,
    timeouts      INT NOT NULL DEFAULT 0,
    last_event_at TIMESTAMP NOT NULL DEFAULT now()
);
"""


async def _install_legacy(pool) -> None:
    async with pool.acquire() as conn:
        await conn.execute(LEGACY_USERS_DDL)
        await conn.execute(LEGACY_SHAME_STATS_DDL)


async def _fk_constraints(pool, table: str) -> list[str]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = to_regclass($1) AND contype = 'f'",
            table,
        )
    return sorted(r["conname"] for r in rows)


# --------------------------------------------------------------------------- #
# 1) Fixtura opravdu reprodukuje původní chybu.
# --------------------------------------------------------------------------- #


async def test_legacy_fk_really_blocks_unverified_user(pg_pool, clean_db):
    """Bez ensure_schema musí legacy cizí klíč zápis odmítnout.

    Kdyby tenhle test přestal platit, znamená to, že legacy fixtura přestala
    reprodukovat incident a zbytek souboru už nic nehlídá.
    """
    await _install_legacy(pg_pool)

    assert await _fk_constraints(pg_pool, "shame_stats") == ["shame_stats_user_id_fkey"]

    with pytest.raises(asyncpg.exceptions.ForeignKeyViolationError):
        async with pg_pool.acquire() as conn:
            await conn.execute("INSERT INTO shame_stats(user_id) VALUES($1)", UNVERIFIED_USER_ID)


# --------------------------------------------------------------------------- #
# 2) Regresní zámek na už provedenou opravu.
# --------------------------------------------------------------------------- #


async def test_ensure_schema_drops_legacy_fk(pg_pool, clean_db):
    await _install_legacy(pg_pool)

    await ShameQueries.ensure_schema(pg_pool)

    assert await _fk_constraints(pg_pool, "shame_stats") == [], (
        "shame_stats má pořád cizí klíč - ensure_schema ho musí shodit, "
        "jinak moderace znovu spadne u každého neověřeného uživatele"
    )


async def test_add_event_works_for_user_missing_in_users(pg_pool, clean_db):
    """Jádro incidentu: moderace neověřeného uživatele po ensure_schema projde."""
    await _install_legacy(pg_pool)
    await ShameQueries.ensure_schema(pg_pool)

    async with pg_pool.acquire() as conn:
        exists = await conn.fetchval("SELECT 1 FROM users WHERE id=$1", UNVERIFIED_USER_ID)
    assert exists is None, "uživatel musí v users chybět, jinak test nic netestuje"

    await ShameQueries.add_event(
        pg_pool,
        user_id=UNVERIFIED_USER_ID,
        kind="warn",
        reason="spam v #general",
        moderator_id=MODERATOR_ID,
    )

    stats = await ShameQueries.get_stats(pg_pool, UNVERIFIED_USER_ID)
    assert stats is not None
    assert stats["warnings"] == 1

    events = await ShameQueries.get_recent_events(pg_pool, UNVERIFIED_USER_ID)
    assert [e["kind"] for e in events] == ["warn"]


async def test_deleting_user_keeps_moderation_history(pg_pool, clean_db):
    """Druhá polovina staré vady: ON DELETE CASCADE mazal historii přestupků.

    Po opravě musí smazání záznamu v ``users`` nechat ``shame_stats`` být -
    jinak by stačilo přijít o řádek v users a přestupky zmizí.
    """
    await _install_legacy(pg_pool)
    await ShameQueries.ensure_schema(pg_pool)

    async with pg_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users(id, login, type, verification) VALUES($1,$2,$3,$4)",
            UNVERIFIED_USER_ID,
            "abc0001",
            0,
            "verified",
        )

    await ShameQueries.add_event(
        pg_pool, user_id=UNVERIFIED_USER_ID, kind="ban", reason="opakovaně", moderator_id=None
    )

    async with pg_pool.acquire() as conn:
        await conn.execute("DELETE FROM users WHERE id=$1", UNVERIFIED_USER_ID)

    stats = await ShameQueries.get_stats(pg_pool, UNVERIFIED_USER_ID)
    assert stats is not None, "smazání uživatele shodilo i jeho moderační statistiky"
    assert stats["bans"] == 1
