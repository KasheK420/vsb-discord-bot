# bot/database/queries/panel_publish_queries.py
#
# Persistence for `panel_publish_queue` — the publish channel from the web's
# embed/role-panel editor to Discord (docs/2026-07-28-db-kontrakt-web.md §5).
#
# Ownership split:
#   * the WEB inserts rows (action + payload + target) and never touches
#     anything else;
#   * the BOT is the only party that ever writes ``status``, ``processed_at``,
#     ``error`` and ``result_message_id``.
#
# Rows are never deleted: the table doubles as the audit trail of what was
# published, and the newest ``done`` row per message is what the bot replays at
# startup to re-register its persistent view.
#
# Every method tolerates ``pool is None`` so a database outage degrades to
# "nothing gets published" instead of taking the bot down.
from __future__ import annotations

import json
from typing import Any

import asyncpg

VALID_ACTIONS = ("publish", "update", "unpublish")
VALID_STATUS = ("pending", "done", "failed")


class PanelPublishQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Create the panel_publish_queue table + indexes. Idempotent."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS panel_publish_queue (
                id                BIGSERIAL PRIMARY KEY,
                created_at        timestamptz NOT NULL DEFAULT now(),
                requested_by      BIGINT,
                channel_id        BIGINT NOT NULL,
                message_id        BIGINT,
                payload           jsonb NOT NULL DEFAULT '{}',
                action            text NOT NULL DEFAULT 'publish'
                                  CHECK (action IN ('publish','update','unpublish')),
                status            text NOT NULL DEFAULT 'pending'
                                  CHECK (status IN ('pending','done','failed')),
                processed_at      timestamptz,
                error             text,
                result_message_id BIGINT
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS ppq_status_idx "
                "ON panel_publish_queue (status, created_at);"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS ppq_live_idx "
                "ON panel_publish_queue (result_message_id, id DESC) "
                "WHERE status = 'done' AND result_message_id IS NOT NULL;"
            )

    @staticmethod
    async def enqueue(
        pool: asyncpg.Pool | None,
        *,
        channel_id: int,
        payload: dict[str, Any] | None,
        action: str = "publish",
        message_id: int | None = None,
        requested_by: int | None = None,
    ) -> int | None:
        """
        INSERT a pending request (bot-side helper; the web writes SQL directly).

        Returns the new row id, or None when there is no pool.
        """
        action = str(action).lower()
        if action not in VALID_ACTIONS:
            raise ValueError(f"invalid action: {action!r}")
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO panel_publish_queue
                    (requested_by, channel_id, message_id, payload, action)
                VALUES ($1, $2, $3, $4::jsonb, $5)
                RETURNING id
                """,
                int(requested_by) if requested_by else None,
                int(channel_id),
                int(message_id) if message_id else None,
                json.dumps(payload or {}, ensure_ascii=False, default=str),
                action,
            )
        return int(row["id"]) if row else None

    @staticmethod
    async def fetch_pending(pool: asyncpg.Pool | None, *, limit: int = 10) -> list[dict[str, Any]]:
        """Oldest pending requests first (FIFO, so edits apply in order)."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM panel_publish_queue WHERE status = 'pending' "
                "ORDER BY id ASC LIMIT $1",
                int(limit),
            )
        return [_decode(r) for r in rows]

    @staticmethod
    async def mark_done(
        pool: asyncpg.Pool | None, row_id: int, *, result_message_id: int | None
    ) -> None:
        """Close a request out as successful."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE panel_publish_queue
                   SET status = 'done', processed_at = now(), error = NULL,
                       result_message_id = $2
                 WHERE id = $1
                """,
                int(row_id),
                int(result_message_id) if result_message_id else None,
            )

    @staticmethod
    async def mark_failed(pool: asyncpg.Pool | None, row_id: int, error: str) -> None:
        """
        Close a request out as failed, with a readable reason.

        ``processed_at`` is set even here so a permanently invalid payload is
        never retried forever — the web shows the error and the editor fixes it
        by enqueueing a NEW row.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE panel_publish_queue
                   SET status = 'failed', processed_at = now(), error = $2
                 WHERE id = $1
                """,
                int(row_id),
                str(error)[:1000],
            )

    @staticmethod
    async def load_live_panels(
        pool: asyncpg.Pool | None, *, limit: int = 200
    ) -> list[dict[str, Any]]:
        """
        The newest successful row per published message, minus the unpublished.

        This is what the bot replays at startup: each row carries the payload
        the live message was built from, which is enough to rebuild the View and
        re-register it so the buttons keep working after a restart.
        """
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT ON (result_message_id) *
                  FROM panel_publish_queue
                 WHERE status = 'done' AND result_message_id IS NOT NULL
                 ORDER BY result_message_id, id DESC
                 LIMIT $1
                """,
                int(limit),
            )
        return [_decode(r) for r in rows if r["action"] != "unpublish"]

    @staticmethod
    async def get(pool: asyncpg.Pool | None, row_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM panel_publish_queue WHERE id = $1", int(row_id)
            )
        return _decode(row) if row else None

    @staticmethod
    async def counts(pool: asyncpg.Pool | None) -> dict[str, int]:
        """{status: count} — for /diag and the health registry."""
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT status, count(*) AS c FROM panel_publish_queue GROUP BY status"
            )
        return {str(r["status"]): int(r["c"]) for r in rows}


def _decode(row: Any) -> dict[str, Any]:
    """
    Row -> dict with ``payload`` guaranteed to be a dict.

    asyncpg hands jsonb back as a str unless a codec is registered, and a row
    written by hand may hold a JSON scalar; both must not explode the loop.
    """
    out = dict(row)
    payload = out.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            payload = {}
    out["payload"] = payload if isinstance(payload, dict) else {}
    return out
