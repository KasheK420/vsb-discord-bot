# bot/database/queries/reverification_queries.py
#
# Persistence for the yearly re-verification campaign.
#
# Until 2026-08 the whole campaign state lived in two JSON files inside the
# container (`data/role_backups.json`, `data/purge_state.json`). The production
# compose, however, mounts only `/app/logs`, so the first Watchtower update would
# have thrown away the role backups of 2,939 people, and nobody would have
# noticed. The state therefore belongs in the database, where the web can see it
# too.
#
# Four tables, one thing each:
#   * `reverification_backups`  — what was removed from whom and whether it came back
#   * `reverification_state`    — single-row state of the running campaign (queue)
#   * `reverification_notices`  — who the prompt was / was not delivered to
#   * `reverification_optouts`  — who picked Host/Absolvent instead of verifying
#
# A campaign is identified by the `campaign` string (typically "2026-08"), so
# next year can be reported separately and old rows need not be deleted.
#
# Every method tolerates ``pool is None``: a database outage means "the audit is
# not written", not a bot crash.
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import asyncpg


def current_campaign(now: datetime | None = None) -> str:
    """Campaign label for the given moment, format ``YYYY-MM`` (pure function)."""
    ts = now or datetime.now()
    return f"{ts.year:04d}-{ts.month:02d}"


class ReverificationQueries:
    # ------------------------------------------------------------------ #
    # Schema
    # ------------------------------------------------------------------ #

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the campaign tables. Idempotent."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS reverification_backups (
                discord_id   BIGINT PRIMARY KEY,
                role_ids     BIGINT[]    NOT NULL DEFAULT '{}',
                campaign     TEXT        NOT NULL DEFAULT '',
                removed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
                restored_at  TIMESTAMPTZ,
                restored_via TEXT
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS reverification_backups_pending_idx "
                "ON reverification_backups (campaign) WHERE restored_at IS NULL;"
            )
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS reverification_state (
                id          SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                campaign    TEXT        NOT NULL DEFAULT '',
                in_progress BOOLEAN     NOT NULL DEFAULT false,
                queue       BIGINT[]    NOT NULL DEFAULT '{}',
                total       INTEGER     NOT NULL DEFAULT 0,
                processed   INTEGER     NOT NULL DEFAULT 0,
                started_at  TIMESTAMPTZ,
                finished_at TIMESTAMPTZ,
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            # Waves (added 2026-08-02, after evaluating the August campaign).
            # ALTER ... IF NOT EXISTS, because the table already exists in
            # production; CREATE TABLE IF NOT EXISTS above would silently skip it.
            for ddl in (
                "ALTER TABLE reverification_state ADD COLUMN IF NOT EXISTS "
                "wave_index INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE reverification_state ADD COLUMN IF NOT EXISTS "
                "wave_remaining INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE reverification_state ADD COLUMN IF NOT EXISTS "
                "wave_started_at TIMESTAMPTZ",
                "ALTER TABLE reverification_state ADD COLUMN IF NOT EXISTS "
                "paused BOOLEAN NOT NULL DEFAULT false",
            ):
                await conn.execute(ddl)

            await conn.execute("""
            CREATE TABLE IF NOT EXISTS reverification_notices (
                discord_id  BIGINT      NOT NULL,
                campaign    TEXT        NOT NULL DEFAULT '',
                method      TEXT        NOT NULL,
                error       TEXT,
                attempts    INTEGER     NOT NULL DEFAULT 1,
                notified_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (discord_id, campaign)
            );
            """)
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS reverification_optouts (
                discord_id BIGINT      NOT NULL,
                campaign   TEXT        NOT NULL DEFAULT '',
                role       TEXT        NOT NULL,
                claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (discord_id, campaign)
            );
            """)

    # ------------------------------------------------------------------ #
    # Role backups
    # ------------------------------------------------------------------ #

    @staticmethod
    async def save_backup(
        pool: asyncpg.Pool | None,
        discord_id: int,
        role_ids: list[int],
        *,
        campaign: str,
    ) -> None:
        """Store the removed roles.

        A repeated call for the same person does **not** overwrite an older,
        unrestored backup with an empty list. That is exactly how roles could be
        lost in August 2026: the second purge run backed up the already stripped
        state. Instead the roles are merged and `removed_at` keeps its original
        value.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO reverification_backups (discord_id, role_ids, campaign)
                VALUES ($1, $2, $3)
                ON CONFLICT (discord_id) DO UPDATE SET
                    role_ids = (
                        SELECT COALESCE(array_agg(DISTINCT r), '{}')
                        FROM unnest(
                            CASE
                                WHEN reverification_backups.restored_at IS NULL
                                THEN reverification_backups.role_ids || EXCLUDED.role_ids
                                ELSE EXCLUDED.role_ids
                            END
                        ) AS r
                    ),
                    campaign = EXCLUDED.campaign,
                    removed_at = CASE
                        WHEN reverification_backups.restored_at IS NULL
                        THEN reverification_backups.removed_at
                        ELSE now()
                    END,
                    restored_at = NULL,
                    restored_via = NULL
                """,
                int(discord_id),
                [int(r) for r in role_ids],
                campaign,
            )

    @staticmethod
    async def get_pending(pool: asyncpg.Pool | None, discord_id: int) -> list[int] | None:
        """Roles waiting to be restored, or ``None`` when there is no backup."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT role_ids FROM reverification_backups "
                "WHERE discord_id = $1 AND restored_at IS NULL",
                int(discord_id),
            )
        return [int(r) for r in row["role_ids"]] if row else None

    @staticmethod
    async def mark_restored(pool: asyncpg.Pool | None, discord_id: int, via: str) -> None:
        """Mark the backup as resolved. ``via`` = sso | claim | staff | expired."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE reverification_backups "
                "SET restored_at = now(), restored_via = $2 "
                "WHERE discord_id = $1 AND restored_at IS NULL",
                int(discord_id),
                via,
            )

    @staticmethod
    async def pending_count(pool: asyncpg.Pool | None, campaign: str | None = None) -> int:
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            if campaign:
                val = await conn.fetchval(
                    "SELECT count(*) FROM reverification_backups "
                    "WHERE restored_at IS NULL AND campaign = $1",
                    campaign,
                )
            else:
                val = await conn.fetchval(
                    "SELECT count(*) FROM reverification_backups WHERE restored_at IS NULL"
                )
        return int(val or 0)

    @staticmethod
    async def restore_stats(pool: asyncpg.Pool | None, campaign: str) -> dict[str, int]:
        """Restore counts by path (sso/claim/staff) + how many are still pending."""
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT COALESCE(restored_via, 'pending') AS via, count(*) AS c "
                "FROM reverification_backups WHERE campaign = $1 GROUP BY 1",
                campaign,
            )
        return {r["via"]: int(r["c"]) for r in rows}

    # ------------------------------------------------------------------ #
    # Campaign state
    # ------------------------------------------------------------------ #

    @staticmethod
    async def load_state(pool: asyncpg.Pool | None) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM reverification_state WHERE id = 1")
        return dict(row) if row else None

    @staticmethod
    async def save_state(
        pool: asyncpg.Pool | None,
        *,
        campaign: str,
        in_progress: bool,
        queue: list[int],
        total: int | None = None,
        processed: int | None = None,
        started: bool = False,
        finished: bool = False,
        wave_index: int | None = None,
        wave_remaining: int | None = None,
        paused: bool | None = None,
        wave_started: bool = False,
    ) -> None:
        """Write the queue state. ``started``/``finished``/``wave_started`` stamp times.

        The wave columns are optional (``None`` = leave untouched), so a routine
        batch-progress write does not overwrite the wave state or the pause.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO reverification_state
                    (id, campaign, in_progress, queue, total, processed,
                     started_at, finished_at, updated_at,
                     wave_index, wave_remaining, paused, wave_started_at)
                VALUES (1, $1, $2, $3, $4, $5,
                        CASE WHEN $6 THEN now() END,
                        CASE WHEN $7 THEN now() END,
                        now(),
                        COALESCE($8, 0), COALESCE($9, 0), COALESCE($10, false),
                        CASE WHEN $11 THEN now() END)
                ON CONFLICT (id) DO UPDATE SET
                    campaign    = EXCLUDED.campaign,
                    in_progress = EXCLUDED.in_progress,
                    queue       = EXCLUDED.queue,
                    total       = COALESCE(EXCLUDED.total, reverification_state.total),
                    processed   = COALESCE(EXCLUDED.processed, reverification_state.processed),
                    started_at  = CASE WHEN $6 THEN now() ELSE reverification_state.started_at END,
                    finished_at = CASE WHEN $7 THEN now() ELSE reverification_state.finished_at END,
                    updated_at  = now(),
                    wave_index     = COALESCE($8, reverification_state.wave_index),
                    wave_remaining = COALESCE($9, reverification_state.wave_remaining),
                    paused         = COALESCE($10, reverification_state.paused),
                    wave_started_at = CASE
                        WHEN $11 THEN now() ELSE reverification_state.wave_started_at END
                """,
                campaign,
                bool(in_progress),
                [int(u) for u in queue],
                total,
                processed,
                bool(started),
                bool(finished),
                wave_index,
                wave_remaining,
                paused,
                bool(wave_started),
            )

    # ------------------------------------------------------------------ #
    # Prompt delivery
    # ------------------------------------------------------------------ #

    @staticmethod
    async def record_notice(
        pool: asyncpg.Pool | None,
        discord_id: int,
        *,
        campaign: str,
        method: str,
        error: str | None = None,
    ) -> None:
        """Record a delivery attempt. ``method`` = dm | channel | failed."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO reverification_notices
                    (discord_id, campaign, method, error)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (discord_id, campaign) DO UPDATE SET
                    method      = EXCLUDED.method,
                    error       = EXCLUDED.error,
                    attempts    = reverification_notices.attempts + 1,
                    notified_at = now()
                """,
                int(discord_id),
                campaign,
                method,
                (error or None) and str(error)[:500],
            )

    @staticmethod
    async def notice_stats(pool: asyncpg.Pool | None, campaign: str) -> dict[str, int]:
        """Delivery breakdown by method: how many DM, how many channel, how many failed."""
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT method, count(*) AS c FROM reverification_notices "
                "WHERE campaign = $1 GROUP BY 1",
                campaign,
            )
        return {r["method"]: int(r["c"]) for r in rows}

    @staticmethod
    async def unreachable(pool: asyncpg.Pool | None, campaign: str, limit: int = 1000) -> list[int]:
        """People whose prompt did not get through by DM: targets of the public reminder."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT discord_id FROM reverification_notices "
                "WHERE campaign = $1 AND method <> 'dm' ORDER BY notified_at LIMIT $2",
                campaign,
                int(limit),
            )
        return [int(r["discord_id"]) for r in rows]

    # ------------------------------------------------------------------ #
    # Opt-out via Host/Absolvent
    # ------------------------------------------------------------------ #

    @staticmethod
    async def record_optout(
        pool: asyncpg.Pool | None, discord_id: int, *, campaign: str, role: str
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO reverification_optouts (discord_id, campaign, role)
                VALUES ($1, $2, $3)
                ON CONFLICT (discord_id, campaign) DO UPDATE SET
                    role = EXCLUDED.role, claimed_at = now()
                """,
                int(discord_id),
                campaign,
                role,
            )

    @staticmethod
    async def optout_stats(pool: asyncpg.Pool | None, campaign: str) -> dict[str, int]:
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT role, count(*) AS c FROM reverification_optouts "
                "WHERE campaign = $1 GROUP BY 1",
                campaign,
            )
        return {r["role"]: int(r["c"]) for r in rows}

    # ------------------------------------------------------------------ #
    # One-off import from the old JSON files
    # ------------------------------------------------------------------ #

    @staticmethod
    async def import_legacy_json(
        pool: asyncpg.Pool | None, path: str | Path, *, campaign: str
    ) -> int:
        """Load `data/role_backups.json` into the table. Returns the row count.

        Runs at startup for as long as the file exists. Rows already in the
        table are not overwritten (``save_backup`` merges them), so a second run
        breaks nothing. The file is **not deleted**: it is the last copy of data
        that exists nowhere else.
        """
        if pool is None:
            return 0
        p = Path(path)
        if not p.exists():
            return 0
        try:
            with open(p, encoding="utf-8") as fh:
                data = json.load(fh)
        except (json.JSONDecodeError, OSError):
            return 0
        if not isinstance(data, dict):
            return 0

        imported = 0
        for raw_id, raw_roles in data.items():
            try:
                uid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if not isinstance(raw_roles, list):
                continue
            roles = []
            for r in raw_roles:
                try:
                    roles.append(int(r))
                except (TypeError, ValueError):
                    continue
            await ReverificationQueries.save_backup(pool, uid, roles, campaign=campaign)
            imported += 1
        return imported
