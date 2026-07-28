# bot/database/queries/bot_actions_queries.py
#
# Persistence for `bot_actions` — the only way the web may make the bot act
# (docs/2026-07-28-kontrakt-ovladani.md).
#
# Ownership split, same shape as panel_publish_queue:
#   * the WEB inserts (requested_by, kind, target_id, payload, reason);
#   * the BOT is the only party that ever writes ``status``, ``started_at``,
#     ``finished_at``, ``error`` and ``result``.
#
# Rows are never updated back to ``pending``: a request is attempted exactly
# once and then closed, because a ban that silently retries itself after an
# outage is far worse than one that a moderator re-issues on purpose. Fixing a
# failed action means inserting a NEW row.
#
# Every method tolerates ``pool is None`` so a database outage degrades to
# "nothing gets executed" instead of taking the bot down.
from __future__ import annotations

import json
from typing import Any

import asyncpg

VALID_STATUS = ("pending", "done", "failed", "refused")

# Retention: the table is an audit trail, so rows outlive the action by a long
# way; 180 days matches the contract.
RETENTION_DAYS = 180
# Anything still pending this long after it was created was almost certainly
# enqueued while the bot was down.
STALE_PENDING_MINUTES = 10


class BotActionsQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the bot_actions table + indexes. Idempotent."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_actions (
                id           BIGSERIAL PRIMARY KEY,
                created_at   timestamptz NOT NULL DEFAULT now(),
                requested_by BIGINT NOT NULL,
                kind         text   NOT NULL,
                target_id    BIGINT,
                payload      jsonb  NOT NULL DEFAULT '{}',
                reason       text   NOT NULL,
                status       text   NOT NULL DEFAULT 'pending'
                             CHECK (status IN ('pending','done','failed','refused')),
                started_at   timestamptz,
                finished_at  timestamptz,
                error        text,
                result       jsonb NOT NULL DEFAULT '{}'
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS bot_actions_pending_idx "
                "ON bot_actions (created_at) WHERE status = 'pending';"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS bot_actions_target_idx "
                "ON bot_actions (target_id, created_at DESC);"
            )

    @staticmethod
    async def enqueue(
        pool: asyncpg.Pool | None,
        *,
        requested_by: int,
        kind: str,
        reason: str,
        target_id: int | None = None,
        payload: dict[str, Any] | None = None,
    ) -> int | None:
        """
        INSERT a pending request (bot-side helper; the web writes SQL directly).

        Returns the new row id, or None when there is no pool.
        """
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO bot_actions (requested_by, kind, target_id, payload, reason)
                VALUES ($1, $2, $3, $4::jsonb, $5)
                RETURNING id
                """,
                int(requested_by),
                str(kind),
                int(target_id) if target_id else None,
                json.dumps(payload or {}, ensure_ascii=False, default=str),
                str(reason),
            )
        return int(row["id"]) if row else None

    @staticmethod
    async def fetch_pending(pool: asyncpg.Pool | None, *, limit: int = 10) -> list[dict[str, Any]]:
        """Oldest pending requests first — FIFO, so a ban cannot overtake the
        unban that was requested before it."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM bot_actions WHERE status = 'pending' "
                "ORDER BY created_at ASC, id ASC LIMIT $1",
                int(limit),
            )
        return [_decode(r) for r in rows]

    @staticmethod
    async def mark_started(pool: asyncpg.Pool | None, row_id: int) -> None:
        """Stamp ``started_at`` so a row visibly in flight is distinguishable
        from one nobody has looked at yet."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE bot_actions SET started_at = now() WHERE id = $1 AND started_at IS NULL",
                int(row_id),
            )

    @staticmethod
    async def finish(
        pool: asyncpg.Pool | None,
        row_id: int,
        *,
        status: str,
        error: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        """
        Close a request out.

        ``finished_at`` is filled for every terminal status — including failures
        — which is what guarantees a row is never retried forever.
        """
        if status not in VALID_STATUS or status == "pending":
            raise ValueError(f"invalid terminal status: {status!r}")
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE bot_actions
                   SET status = $2,
                       finished_at = now(),
                       started_at = COALESCE(started_at, now()),
                       error = $3,
                       result = $4::jsonb
                 WHERE id = $1
                """,
                int(row_id),
                str(status),
                (str(error)[:1000] if error else None),
                json.dumps(result or {}, ensure_ascii=False, default=str),
            )

    @staticmethod
    async def fail_stale_pending(
        pool: asyncpg.Pool | None,
        *,
        older_than_minutes: int = STALE_PENDING_MINUTES,
        error: str = "Bot byl mimo provoz, akce se neprovedla.",
    ) -> int:
        """
        Close out requests that waited through a downtime.

        Executing a day-old ban the moment the bot comes back would be a nasty
        surprise for everyone involved, so anything older than the window is
        marked failed and the moderator re-issues it if it still matters.
        Returns how many rows were closed.
        """
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                UPDATE bot_actions
                   SET status = 'failed', finished_at = now(), error = $2,
                       started_at = COALESCE(started_at, now())
                 WHERE status = 'pending'
                   AND created_at < now() - ($1 || ' minutes')::interval
                RETURNING id
                """,
                str(int(older_than_minutes)),
                str(error)[:1000],
            )
        return len(rows)

    @staticmethod
    async def purge_old(pool: asyncpg.Pool | None, *, days: int = RETENTION_DAYS) -> int:
        """Drop finished rows past the retention window. Returns the count."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                DELETE FROM bot_actions
                 WHERE status <> 'pending'
                   AND created_at < now() - ($1 || ' days')::interval
                RETURNING id
                """,
                str(int(days)),
            )
        return len(rows)

    @staticmethod
    async def get(pool: asyncpg.Pool | None, row_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM bot_actions WHERE id = $1", int(row_id))
        return _decode(row) if row else None

    @staticmethod
    async def counts(pool: asyncpg.Pool | None) -> dict[str, int]:
        """{status: count} — for /diag and the health registry."""
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT status, count(*) AS c FROM bot_actions GROUP BY status"
            )
        return {str(r["status"]): int(r["c"]) for r in rows}


def _decode(row: Any) -> dict[str, Any]:
    """
    Row -> dict with ``payload`` and ``result`` guaranteed to be dicts.

    asyncpg hands jsonb back as a str unless a codec is registered, and a row
    written by hand may hold a JSON scalar or plain garbage; neither must be
    able to explode the loop.
    """
    out = dict(row)
    for key in ("payload", "result"):
        value = out.get(key)
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                value = {}
        out[key] = value if isinstance(value, dict) else {}
    return out
