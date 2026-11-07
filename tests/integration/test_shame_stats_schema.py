"""
Integration tests for the ``shame_stats`` schema (incident 2026-07-28, moderation
crashed for unverified users).

What happened
-------------
The legacy schema attached a foreign key from ``shame_stats.user_id`` to ``users(id)``
(``ON DELETE CASCADE``). The table already existed, so ``CREATE TABLE IF NOT
EXISTS`` in ``ShameQueries.ensure_schema`` was skipped and the constraint silently
survived. Consequence: ``add_event`` failed with ``ForeignKeyViolationError`` for
everyone not verified via VŠB SSO - i.e. exactly the users moderation exists for.

The fix is already in the code (``ALTER TABLE shame_stats DROP CONSTRAINT IF EXISTS
shame_stats_user_id_fkey``). These tests are a **regression lock** - if someone
deletes that line during a cleanup, it fails here, not in production.

The legacy DDL matches the production table (``\\d shame_stats`` / ``\\d users`` on
the production database, 2026-08-02) plus the foreign key that was removed by the
fix. The auto-generated constraint name ``shame_stats_user_id_fkey`` is exactly the
one ``ensure_schema`` targets.
"""

from __future__ import annotations

import os
import sys

import asyncpg
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.database.queries.shame_queries import ShameQueries

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# Unverified user: deliberately NOT in `users`.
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
# 1) The fixture really reproduces the original bug.
# --------------------------------------------------------------------------- #


async def test_legacy_fk_really_blocks_unverified_user(pg_pool, clean_db):
    """Without ensure_schema the legacy foreign key must reject the write.

    If this test ever stops holding, the legacy fixture no longer reproduces the
    incident and the rest of the file guards nothing.
    """
    await _install_legacy(pg_pool)

    assert await _fk_constraints(pg_pool, "shame_stats") == ["shame_stats_user_id_fkey"]

    with pytest.raises(asyncpg.exceptions.ForeignKeyViolationError):
        async with pg_pool.acquire() as conn:
            await conn.execute("INSERT INTO shame_stats(user_id) VALUES($1)", UNVERIFIED_USER_ID)


# --------------------------------------------------------------------------- #
# 2) Regression lock on the fix already applied.
# --------------------------------------------------------------------------- #


async def test_ensure_schema_drops_legacy_fk(pg_pool, clean_db):
    await _install_legacy(pg_pool)

    await ShameQueries.ensure_schema(pg_pool)

    assert await _fk_constraints(pg_pool, "shame_stats") == [], (
        "shame_stats má pořád cizí klíč - ensure_schema ho musí shodit, "
        "jinak moderace znovu spadne u každého neověřeného uživatele"
    )


async def test_add_event_works_for_user_missing_in_users(pg_pool, clean_db):
    """Core of the incident: moderating an unverified user works after ensure_schema."""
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
    """The second half of the old defect: ON DELETE CASCADE deleted offence history.

    After the fix, deleting a row in ``users`` must leave ``shame_stats`` alone -
    otherwise losing a row in users would be enough to make the offences vanish.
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
