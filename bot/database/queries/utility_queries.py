# bot/database/queries/utility_queries.py
#
# Persistence layer for the utility cogs (polls, reminders, giveaways, tags).
#
# Design notes:
#   * The existing `polls` table in schema.sql has an unrelated fixed shape
#     (id/start/end/author/type/title/options/emojis) used by the legacy poll
#     system. To avoid clashing with it we keep our live-vote poll state in two
#     dedicated tables — `util_polls` (metadata, keyed by the Discord message id)
#     and `poll_votes` (one row per (message_id, user_id) = one vote each).
#   * All methods tolerate ``pool is None`` gracefully so the bot keeps running
#     when the DB is unavailable (mirrors LotteryQueries).
#   * Pure, testable helpers (duration parsing, winner draw, option validation)
#     live in ``bot/utils/utility_logic.py`` — this module is DB-only.
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import asyncpg


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class PollVoteQueries:
    """Live polls with one toggleable vote per user."""

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS util_polls(
              message_id BIGINT PRIMARY KEY,
              channel_id BIGINT NOT NULL,
              guild_id   BIGINT NOT NULL,
              author_id  BIGINT NOT NULL,
              question   TEXT NOT NULL,
              options    JSONB NOT NULL,
              closed     BOOLEAN NOT NULL DEFAULT FALSE,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS poll_votes(
              message_id BIGINT NOT NULL,
              user_id    BIGINT NOT NULL,
              option_idx INT NOT NULL,
              voted_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
              PRIMARY KEY (message_id, user_id)
            );
            """
            )

    @staticmethod
    async def create_poll(
        pool: asyncpg.Pool | None,
        *,
        message_id: int,
        channel_id: int,
        guild_id: int,
        author_id: int,
        question: str,
        options: list[str],
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO util_polls(message_id, channel_id, guild_id, author_id, question, options)
            VALUES ($1,$2,$3,$4,$5,$6)
            ON CONFLICT (message_id) DO NOTHING
            """,
                message_id,
                channel_id,
                guild_id,
                author_id,
                question,
                json.dumps(options),
            )

    @staticmethod
    async def get_poll(pool: asyncpg.Pool | None, message_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM util_polls WHERE message_id=$1", message_id)
        if not row:
            return None
        d = dict(row)
        opts = d.get("options")
        d["options"] = json.loads(opts) if isinstance(opts, str) else (opts or [])
        return d

    @staticmethod
    async def all_open_polls(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM util_polls WHERE closed = FALSE")
        out = []
        for row in rows:
            d = dict(row)
            opts = d.get("options")
            d["options"] = json.loads(opts) if isinstance(opts, str) else (opts or [])
            out.append(d)
        return out

    @staticmethod
    async def toggle_vote(
        pool: asyncpg.Pool | None, message_id: int, user_id: int, option_idx: int
    ) -> str:
        """Toggle a user's vote.

        Returns 'added', 'changed' or 'removed'. One vote per user — voting the
        same option again removes it; voting a different option moves it.
        """
        if pool is None:
            return "added"
        async with pool.acquire() as conn:
            async with conn.transaction():
                existing = await conn.fetchval(
                    "SELECT option_idx FROM poll_votes WHERE message_id=$1 AND user_id=$2",
                    message_id,
                    user_id,
                )
                if existing is None:
                    await conn.execute(
                        "INSERT INTO poll_votes(message_id, user_id, option_idx) VALUES ($1,$2,$3)",
                        message_id,
                        user_id,
                        option_idx,
                    )
                    return "added"
                if int(existing) == option_idx:
                    await conn.execute(
                        "DELETE FROM poll_votes WHERE message_id=$1 AND user_id=$2",
                        message_id,
                        user_id,
                    )
                    return "removed"
                await conn.execute(
                    "UPDATE poll_votes SET option_idx=$3, voted_at=now() WHERE message_id=$1 AND user_id=$2",
                    message_id,
                    user_id,
                    option_idx,
                )
                return "changed"

    @staticmethod
    async def vote_counts(pool: asyncpg.Pool | None, message_id: int) -> dict[int, int]:
        """Return {option_idx: count}."""
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT option_idx, COUNT(*) AS c FROM poll_votes WHERE message_id=$1 GROUP BY option_idx",
                message_id,
            )
        return {int(r["option_idx"]): int(r["c"]) for r in rows}

    @staticmethod
    async def close_poll(pool: asyncpg.Pool | None, message_id: int) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("UPDATE util_polls SET closed=TRUE WHERE message_id=$1", message_id)


class ReminderQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS reminders(
              id BIGSERIAL PRIMARY KEY,
              user_id    BIGINT NOT NULL,
              channel_id BIGINT NOT NULL,
              guild_id   BIGINT,
              text       TEXT NOT NULL,
              due_at     TIMESTAMPTZ NOT NULL,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              delivered  BOOLEAN NOT NULL DEFAULT FALSE
            );
            """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(due_at) WHERE delivered = FALSE;"
            )

    @staticmethod
    async def add(
        pool: asyncpg.Pool | None,
        *,
        user_id: int,
        channel_id: int,
        guild_id: int | None,
        text: str,
        due_at: datetime,
    ) -> int | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            return await conn.fetchval(
                """
            INSERT INTO reminders(user_id, channel_id, guild_id, text, due_at)
            VALUES ($1,$2,$3,$4,$5) RETURNING id
            """,
                user_id,
                channel_id,
                guild_id,
                text,
                due_at,
            )

    @staticmethod
    async def due(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM reminders WHERE delivered = FALSE AND due_at <= now() ORDER BY due_at"
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def mark_delivered(pool: asyncpg.Pool | None, reminder_id: int) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("UPDATE reminders SET delivered=TRUE WHERE id=$1", reminder_id)

    @staticmethod
    async def count_for_user(pool: asyncpg.Pool | None, user_id: int) -> int:
        """Number of pending (undelivered) reminders for a user."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            return int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM reminders WHERE user_id=$1 AND delivered = FALSE",
                    user_id,
                )
            )

    @staticmethod
    async def list_for_user(pool: asyncpg.Pool | None, user_id: int) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM reminders WHERE user_id=$1 AND delivered = FALSE ORDER BY due_at",
                user_id,
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def cancel(pool: asyncpg.Pool | None, reminder_id: int, user_id: int) -> bool:
        """Delete an undelivered reminder owned by the user. Returns True if removed."""
        if pool is None:
            return False
        async with pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM reminders WHERE id=$1 AND user_id=$2 AND delivered = FALSE",
                reminder_id,
                user_id,
            )
        # asyncpg returns e.g. 'DELETE 1'
        return res.endswith("1")


class GiveawayQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS giveaways(
              message_id BIGINT PRIMARY KEY,
              channel_id BIGINT NOT NULL,
              guild_id   BIGINT NOT NULL,
              host_id    BIGINT NOT NULL,
              prize      TEXT NOT NULL,
              winners    INT NOT NULL DEFAULT 1,
              end_at     TIMESTAMPTZ NOT NULL,
              ended      BOOLEAN NOT NULL DEFAULT FALSE,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS giveaway_entries(
              message_id BIGINT NOT NULL,
              user_id    BIGINT NOT NULL,
              entered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              PRIMARY KEY (message_id, user_id)
            );
            """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_giveaways_end ON giveaways(end_at) WHERE ended = FALSE;"
            )

    @staticmethod
    async def create(
        pool: asyncpg.Pool | None,
        *,
        message_id: int,
        channel_id: int,
        guild_id: int,
        host_id: int,
        prize: str,
        winners: int,
        end_at: datetime,
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO giveaways(message_id, channel_id, guild_id, host_id, prize, winners, end_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7)
            ON CONFLICT (message_id) DO NOTHING
            """,
                message_id,
                channel_id,
                guild_id,
                host_id,
                prize,
                winners,
                end_at,
            )

    @staticmethod
    async def toggle_entry(pool: asyncpg.Pool | None, message_id: int, user_id: int) -> bool:
        """Toggle a giveaway entry. Returns True if now entered, False if left."""
        if pool is None:
            return True
        async with pool.acquire() as conn:
            async with conn.transaction():
                exists = await conn.fetchval(
                    "SELECT 1 FROM giveaway_entries WHERE message_id=$1 AND user_id=$2",
                    message_id,
                    user_id,
                )
                if exists:
                    await conn.execute(
                        "DELETE FROM giveaway_entries WHERE message_id=$1 AND user_id=$2",
                        message_id,
                        user_id,
                    )
                    return False
                await conn.execute(
                    "INSERT INTO giveaway_entries(message_id, user_id) VALUES ($1,$2)",
                    message_id,
                    user_id,
                )
                return True

    @staticmethod
    async def entry_count(pool: asyncpg.Pool | None, message_id: int) -> int:
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            return int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM giveaway_entries WHERE message_id=$1", message_id
                )
            )

    @staticmethod
    async def entrants(pool: asyncpg.Pool | None, message_id: int) -> list[int]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT user_id FROM giveaway_entries WHERE message_id=$1", message_id
            )
        return [int(r["user_id"]) for r in rows]

    @staticmethod
    async def get(pool: asyncpg.Pool | None, message_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM giveaways WHERE message_id=$1", message_id)
        return dict(row) if row else None

    @staticmethod
    async def due(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM giveaways WHERE ended = FALSE AND end_at <= now() ORDER BY end_at"
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def all_active(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM giveaways WHERE ended = FALSE")
        return [dict(r) for r in rows]

    @staticmethod
    async def mark_ended(pool: asyncpg.Pool | None, message_id: int) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("UPDATE giveaways SET ended=TRUE WHERE message_id=$1", message_id)


class TagQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS tags(
              guild_id   BIGINT NOT NULL,
              name       TEXT NOT NULL,
              content    TEXT NOT NULL,
              author_id  BIGINT NOT NULL,
              uses       BIGINT NOT NULL DEFAULT 0,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              PRIMARY KEY (guild_id, name)
            );
            """
            )

    @staticmethod
    async def set_tag(
        pool: asyncpg.Pool | None,
        *,
        guild_id: int,
        name: str,
        content: str,
        author_id: int,
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            INSERT INTO tags(guild_id, name, content, author_id)
            VALUES ($1,$2,$3,$4)
            ON CONFLICT (guild_id, name)
            DO UPDATE SET content = EXCLUDED.content,
                          author_id = EXCLUDED.author_id,
                          updated_at = now()
            """,
                guild_id,
                name,
                content,
                author_id,
            )

    @staticmethod
    async def get_tag(pool: asyncpg.Pool | None, guild_id: int, name: str) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM tags WHERE guild_id=$1 AND name=$2", guild_id, name
            )
            if row:
                await conn.execute(
                    "UPDATE tags SET uses = uses + 1 WHERE guild_id=$1 AND name=$2",
                    guild_id,
                    name,
                )
        return dict(row) if row else None

    @staticmethod
    async def list_tags(pool: asyncpg.Pool | None, guild_id: int) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT name, uses FROM tags WHERE guild_id=$1 ORDER BY name", guild_id
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def delete_tag(pool: asyncpg.Pool | None, guild_id: int, name: str) -> bool:
        if pool is None:
            return False
        async with pool.acquire() as conn:
            res = await conn.execute(
                "DELETE FROM tags WHERE guild_id=$1 AND name=$2", guild_id, name
            )
        return res.endswith("1")
