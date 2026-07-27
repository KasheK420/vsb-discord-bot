# bot/database/queries/moderation_queue_queries.py
#
# Persistence for `moderation_queue` — the review queue shared with the web
# (docs/2026-07-28-db-kontrakt-web.md, section 2).
#
# Ownership split:
#   * the bot INSERTs pending rows, expires stale ones on startup, and is the
#     ONLY party that ever sets ``executed_at`` / ``error``;
#   * the web may only move ``pending -> approved|rejected`` together with
#     ``decided_by`` / ``decided_source='web'`` / ``decided_at``.
#
# Every method tolerates ``pool is None`` so a database outage degrades the
# queue back to the in-memory behaviour instead of taking the bot down.
from __future__ import annotations

import json
from typing import Any

import asyncpg

VALID_STATUS = ("pending", "approved", "rejected", "expired")
VALID_SEVERITY = ("low", "medium", "high")
VALID_SOURCE = ("discord", "web")

# Contract: pending rows older than this are expired at startup.
PENDING_EXPIRY_HOURS = 48


def is_stale_pending(created_at: Any, now: Any, *, hours: int = PENDING_EXPIRY_HOURS) -> bool:
    """
    Pure mirror of the SQL predicate used by :meth:`expire_stale_pending`
    (``created_at < now() - interval``).

    Used as a belt-and-braces filter when rehydrating the in-memory queue, so a
    row that somehow escaped the UPDATE (clock skew, a failed startup pass) is
    never resurrected as pending. Unknown/None timestamps count as NOT stale —
    losing a queue item is worse than keeping one too long.
    """
    if created_at is None or now is None:
        return False
    try:
        age = (now - created_at).total_seconds()
    except (TypeError, AttributeError):
        return False
    return age > hours * 3600


def normalize_severity(value: str | None) -> str:
    """Coerce anything into a severity the CHECK constraint accepts."""
    v = str(value or "").strip().lower()
    return v if v in VALID_SEVERITY else "medium"


def severity_from_score(score: int, violations: list[str] | None = None) -> str:
    """
    Map the moderation service's internal suspicion score (and violations) onto
    the contract's three-value severity. Pure — unit-testable without Discord.
    """
    names = {str(v).lower() for v in (violations or [])}
    if any("hate" in n for n in names):
        return "high"
    try:
        score = int(score)
    except (TypeError, ValueError):
        score = 0
    if score >= 40:
        return "high"
    if score >= 12:
        return "medium"
    return "low"


class ModerationQueueQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the moderation_queue table + index. Idempotent."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS moderation_queue (
                id             BIGSERIAL PRIMARY KEY,
                created_at     timestamptz NOT NULL DEFAULT now(),
                message_id     BIGINT,
                channel_id     BIGINT NOT NULL,
                user_id        BIGINT NOT NULL,
                content        text NOT NULL,
                reason         text NOT NULL,
                severity       text NOT NULL DEFAULT 'medium'
                               CHECK (severity IN ('low','medium','high')),
                ai_meta        jsonb NOT NULL DEFAULT '{}',
                status         text NOT NULL DEFAULT 'pending'
                               CHECK (status IN ('pending','approved','rejected','expired')),
                decided_by     BIGINT,
                decided_source text CHECK (decided_source IN ('discord','web')),
                decided_at     timestamptz,
                executed_at    timestamptz,
                error          text
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS mq_status_idx ON moderation_queue (status, created_at);"
            )

    @staticmethod
    async def enqueue(
        pool: asyncpg.Pool | None,
        *,
        message_id: int | None,
        channel_id: int,
        user_id: int,
        content: str,
        reason: str,
        severity: str = "medium",
        ai_meta: dict[str, Any] | None = None,
    ) -> int | None:
        """INSERT a pending item, returning its id (None when there is no pool)."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO moderation_queue
                    (message_id, channel_id, user_id, content, reason, severity, ai_meta)
                VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)
                RETURNING id
                """,
                int(message_id) if message_id else None,
                int(channel_id),
                int(user_id),
                (content or "")[:4000],
                (reason or "")[:1000],
                normalize_severity(severity),
                json.dumps(ai_meta or {}, ensure_ascii=False, default=str),
            )
        return int(row["id"]) if row else None

    @staticmethod
    async def expire_stale_pending(
        pool: asyncpg.Pool | None, *, hours: int = PENDING_EXPIRY_HOURS
    ) -> int:
        """
        Mark pending rows older than ``hours`` as ``expired`` (startup housekeeping).
        Returns how many rows were expired.
        """
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                UPDATE moderation_queue
                   SET status = 'expired',
                       decided_at = COALESCE(decided_at, now()),
                       executed_at = COALESCE(executed_at, now())
                 WHERE status = 'pending'
                   AND created_at < now() - ($1 || ' hours')::interval
                RETURNING id
                """,
                str(int(hours)),
            )
        return len(rows)

    @staticmethod
    async def load_pending(pool: asyncpg.Pool | None, *, limit: int = 500) -> list[dict[str, Any]]:
        """All still-pending rows, oldest first (rehydrates the in-memory queue)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM moderation_queue WHERE status = 'pending' "
                "ORDER BY created_at ASC LIMIT $1",
                int(limit),
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def fetch_executable(
        pool: asyncpg.Pool | None, *, limit: int = 25
    ) -> list[dict[str, Any]]:
        """
        Decisions waiting to be carried out: approved/rejected with no
        ``executed_at`` yet — regardless of whether Discord or the web decided.
        """
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM moderation_queue
                 WHERE status IN ('approved','rejected')
                   AND executed_at IS NULL
                 ORDER BY decided_at ASC NULLS FIRST, id ASC
                 LIMIT $1
                """,
                int(limit),
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def decide(
        pool: asyncpg.Pool | None,
        row_id: int,
        *,
        status: str,
        decided_by: int | None,
        decided_source: str = "discord",
    ) -> dict[str, Any] | None:
        """
        Record a decision on a still-pending row. ``WHERE status='pending'`` acts
        as the optimistic lock, so a Discord button and the web racing on the
        same row cannot both win. Returns the updated row, or None when the row
        was already decided / does not exist / there is no pool.
        """
        status = str(status).lower()
        if status not in ("approved", "rejected"):
            raise ValueError(f"invalid decision status: {status!r}")
        if decided_source not in VALID_SOURCE:
            raise ValueError(f"invalid decided_source: {decided_source!r}")
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE moderation_queue
                   SET status = $2,
                       decided_by = $3,
                       decided_source = $4,
                       decided_at = now()
                 WHERE id = $1 AND status = 'pending'
                RETURNING *
                """,
                int(row_id),
                status,
                int(decided_by) if decided_by else None,
                decided_source,
            )
        return dict(row) if row else None

    @staticmethod
    async def mark_executed(
        pool: asyncpg.Pool | None, row_id: int, *, error: str | None = None
    ) -> None:
        """
        Close a decision out. ``executed_at`` is set even on failure (with the
        reason in ``error``) so a permanently failing row can never be retried
        forever.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE moderation_queue SET executed_at = now(), error = $2 WHERE id = $1",
                int(row_id),
                str(error)[:1000] if error else None,
            )

    @staticmethod
    async def get(pool: asyncpg.Pool | None, row_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM moderation_queue WHERE id = $1", int(row_id))
        return dict(row) if row else None

    @staticmethod
    async def counts(pool: asyncpg.Pool | None) -> dict[str, int]:
        """{status: count} — used by /diag and the health registry."""
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT status, count(*) AS c FROM moderation_queue GROUP BY status"
            )
        return {str(r["status"]): int(r["c"]) for r in rows}
