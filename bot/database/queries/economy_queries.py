# bot/database/queries/economy_queries.py
#
# Two distinct currencies live in the xp_stats table — keep them conceptually
# separate:
#   * xp     — PASSIVE activity metric. Earned automatically from messages and
#              received reactions. Drives `level` and the activity leaderboard.
#              It is never spent and is the basis of the leveling curve below.
#   * points — the GAME CURRENCY. Spent/won in casino, gambling and the shop.
#              Activity also grants a small, *consistent* amount of points so a
#              fresh user has something to play with, but games operate purely on
#              `points` and never touch `xp`.
#
# Leveling curve (documented once here so it is the single source of truth):
#   level = floor(sqrt(xp / 50))  (clamped to a minimum of 1)
# This is a classic square-root curve: each successive level needs more xp than
# the last (level N is reached at xp = 50 * N^2), giving a gentle early ramp and
# a slower late grind. The level is *derived* from accumulated xp, so existing
# xp is preserved — the column is simply recomputed on every award, no reset.
from __future__ import annotations

import math
from typing import Any

import asyncpg

# xp needed per level step; level = floor(sqrt(xp / XP_PER_LEVEL_UNIT))
XP_PER_LEVEL_UNIT = 50


def xp_to_level(xp: int) -> int:
    """Pure leveling curve: level = max(1, floor(sqrt(xp / 50))).

    Monotonic non-decreasing in xp. Levels start at 1 (never 0/negative even for
    0 or negative xp), so the displayed level matches the table default of 1.
    """
    if xp <= 0:
        return 1
    return max(1, int(math.isqrt(int(xp) // XP_PER_LEVEL_UNIT)))


def level_to_xp(level: int) -> int:
    """Minimum xp required to *reach* the given level (inverse of xp_to_level)."""
    if level <= 1:
        return 0
    return XP_PER_LEVEL_UNIT * level * level


class EconomyQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS xp_stats(
              user_id BIGINT PRIMARY KEY,
              xp BIGINT NOT NULL DEFAULT 0,
              points BIGINT NOT NULL DEFAULT 0,
              level INT NOT NULL DEFAULT 1,
              messages BIGINT NOT NULL DEFAULT 0,
              reactions_received BIGINT NOT NULL DEFAULT 0,
              daily_xp BIGINT NOT NULL DEFAULT 0,
              daily_xp_date DATE NOT NULL DEFAULT CURRENT_DATE,
              last_updated TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS xp_events(
              id BIGSERIAL PRIMARY KEY,
              user_id BIGINT NOT NULL,
              kind TEXT NOT NULL,
              delta_xp INT NOT NULL,
              delta_points INT NOT NULL,
              meta TEXT,
              at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_xp_events_user_at ON xp_events(user_id, at desc);"
            )
            # Daily-reward bookkeeping (added incrementally; older tables get the
            # columns via ALTER so existing data — 13+ users — is preserved).
            await conn.execute(
                "ALTER TABLE xp_stats ADD COLUMN IF NOT EXISTS daily_last_claim TIMESTAMPTZ;"
            )
            await conn.execute(
                "ALTER TABLE xp_stats ADD COLUMN IF NOT EXISTS daily_streak INT NOT NULL DEFAULT 0;"
            )

    @staticmethod
    async def _ensure_row(conn: asyncpg.Connection, user_id: int) -> None:
        """Ensure user exists in xp_stats table."""
        await conn.execute(
            """
        INSERT INTO xp_stats(user_id, daily_xp, daily_xp_date) 
        VALUES($1, 0, CURRENT_DATE)
        ON CONFLICT (user_id) DO NOTHING
        """,
            user_id,
        )

    @staticmethod
    async def add_message_xp(pool: asyncpg.Pool | None, user_id: int, xp: int, points: int) -> None:
        """Add XP and points for a message. user_id must be int. No-op if pool is None."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await EconomyQueries._ensure_row(conn, user_id)
            await conn.execute(
                """
            UPDATE xp_stats
               SET xp = xp + $2,
                   points = points + $3,
                   messages = messages + 1,
                   level = GREATEST(1, floor(sqrt((xp + $2)::float8 / $4))::int),
                   daily_xp = CASE WHEN daily_xp_date = CURRENT_DATE THEN daily_xp + $2 ELSE $2 END,
                   daily_xp_date = CURRENT_DATE,
                   last_updated = now()
             WHERE user_id = $1
            """,
                user_id,
                xp,
                points,
                XP_PER_LEVEL_UNIT,
            )
            await conn.execute(
                """
            INSERT INTO xp_events(user_id, kind, delta_xp, delta_points, meta)
            VALUES ($1,'message',$2,$3,NULL)
            """,
                user_id,
                xp,
                points,
            )

    @staticmethod
    async def add_reaction_received(
        pool: asyncpg.Pool | None, user_id: int, xp: int, points: int, meta: str
    ) -> None:
        """Add XP for reaction received. user_id must be int. No-op if pool is None."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await EconomyQueries._ensure_row(conn, user_id)
            await conn.execute(
                """
            UPDATE xp_stats
               SET xp = xp + $2,
                   points = points + $3,
                   reactions_received = reactions_received + 1,
                   level = GREATEST(1, floor(sqrt((xp + $2)::float8 / $4))::int),
                   daily_xp = CASE WHEN daily_xp_date = CURRENT_DATE THEN daily_xp + $2 ELSE $2 END,
                   daily_xp_date = CURRENT_DATE,
                   last_updated = now()
             WHERE user_id = $1
            """,
                user_id,
                xp,
                points,
                XP_PER_LEVEL_UNIT,
            )
            await conn.execute(
                """
            INSERT INTO xp_events(user_id, kind, delta_xp, delta_points, meta)
            VALUES ($1,'reaction_received',$2,$3,$4)
            """,
                user_id,
                xp,
                points,
                meta,
            )

    @staticmethod
    async def get_stats(pool: asyncpg.Pool | None, user_id: int) -> dict[str, Any] | None:
        """Get user stats. user_id must be int. Returns None if pool is None."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM xp_stats WHERE user_id=$1", user_id)
        return dict(row) if row else None

    @staticmethod
    async def adjust_points(
        pool: asyncpg.Pool | None,
        user_id: int,
        delta_points: int,
        *,
        delta_xp: int = 0,
        meta: str = "adjust",
    ) -> dict[str, Any]:
        """Atomic points adjustment. user_id must be int.

        Raises RuntimeError if pool is None so callers (casino/shop) treat a DB
        outage like any other failed spend/award and show a friendly message,
        rather than silently swallowing a bet."""
        if pool is None:
            raise RuntimeError("Databáze není dostupná")
        async with pool.acquire() as conn:
            async with conn.transaction():
                await EconomyQueries._ensure_row(conn, user_id)
                row = await conn.fetchrow(
                    "SELECT points FROM xp_stats WHERE user_id=$1 FOR UPDATE", user_id
                )
                new_points = int(row["points"]) + int(delta_points)
                if new_points < 0:
                    raise ValueError("Insufficient points")
                await conn.execute(
                    """
                UPDATE xp_stats
                   SET points = points + $2,
                       xp = xp + $3,
                       level = GREATEST(1, floor(sqrt((xp + $3)::float8 / $4))::int),
                       last_updated = now()
                 WHERE user_id = $1
                """,
                    user_id,
                    delta_points,
                    delta_xp,
                    XP_PER_LEVEL_UNIT,
                )
                await conn.execute(
                    """
                INSERT INTO xp_events(user_id, kind, delta_xp, delta_points, meta)
                VALUES ($1,'admin_adjust',$2,$3,$4)
                """,
                    user_id,
                    delta_xp,
                    delta_points,
                    meta,
                )
                out = await conn.fetchrow("SELECT * FROM xp_stats WHERE user_id=$1", user_id)
                return dict(out)

    @staticmethod
    async def spend_points(
        pool: asyncpg.Pool, user_id: int, amount: int, *, meta: str
    ) -> dict[str, Any]:
        """Spend points. user_id must be int."""
        if amount <= 0:
            raise ValueError("Amount must be > 0")
        return await EconomyQueries.adjust_points(pool, user_id, -amount, delta_xp=0, meta=meta)

    @staticmethod
    async def award_points(
        pool: asyncpg.Pool, user_id: int, amount: int, *, meta: str
    ) -> dict[str, Any]:
        """Award points. user_id must be int."""
        if amount <= 0:
            return await EconomyQueries.get_stats(pool, user_id) or {
                "user_id": user_id,
                "points": 0,
            }
        return await EconomyQueries.adjust_points(pool, user_id, amount, delta_xp=0, meta=meta)

    @staticmethod
    async def leaderboard(
        pool: asyncpg.Pool | None, by: str = "xp", limit: int = 10, offset: int = 0
    ) -> list[dict[str, Any]]:
        """Get leaderboard page. Returns list with user_id as BIGINT.

        ``by`` is whitelisted (never interpolated raw) to avoid SQL injection.
        ``offset`` supports paging. Empty list if pool is None.
        """
        if pool is None:
            return []
        by = by if by in ("xp", "points", "messages", "reactions_received") else "xp"
        limit = max(1, int(limit))
        offset = max(0, int(offset))
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
            SELECT user_id, xp, points, messages, reactions_received, level
            FROM xp_stats
            ORDER BY {by} DESC, user_id ASC
            LIMIT $1 OFFSET $2
            """,
                limit,
                offset,
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def count_users(pool: asyncpg.Pool | None) -> int:
        """Total number of rows in xp_stats (for leaderboard paging). 0 if no DB."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            val = await conn.fetchval("SELECT COUNT(*) FROM xp_stats")
        return int(val or 0)

    @staticmethod
    async def transfer_points(
        pool: asyncpg.Pool | None,
        from_user: int,
        to_user: int,
        amount: int,
        *,
        meta: str = "pay",
    ) -> dict[str, Any]:
        """Atomically move ``amount`` points from one user to another.

        Both rows are locked in a deterministic order (lowest id first) inside a
        single transaction so two simultaneous transfers can never deadlock or
        double-spend. Raises ValueError on bad amount / insufficient funds /
        self-transfer; RuntimeError if the DB is down.
        Returns {'from': <from points>, 'to': <to points>}.
        """
        if pool is None:
            raise RuntimeError("Databáze není dostupná")
        if amount <= 0:
            raise ValueError("Amount must be > 0")
        if from_user == to_user:
            raise ValueError("Cannot transfer to self")
        async with pool.acquire() as conn:
            async with conn.transaction():
                await EconomyQueries._ensure_row(conn, from_user)
                await EconomyQueries._ensure_row(conn, to_user)
                # Lock both rows in a stable order to avoid deadlocks.
                lo, hi = sorted((from_user, to_user))
                await conn.fetch(
                    "SELECT user_id FROM xp_stats WHERE user_id = ANY($1::bigint[]) ORDER BY user_id FOR UPDATE",
                    [lo, hi],
                )
                src = await conn.fetchrow("SELECT points FROM xp_stats WHERE user_id=$1", from_user)
                if int(src["points"]) < amount:
                    raise ValueError("Insufficient points")
                await conn.execute(
                    "UPDATE xp_stats SET points = points - $2, last_updated = now() WHERE user_id=$1",
                    from_user,
                    amount,
                )
                await conn.execute(
                    "UPDATE xp_stats SET points = points + $2, last_updated = now() WHERE user_id=$1",
                    to_user,
                    amount,
                )
                await conn.execute(
                    "INSERT INTO xp_events(user_id, kind, delta_xp, delta_points, meta) VALUES ($1,'transfer_out',0,$2,$3)",
                    from_user,
                    -amount,
                    meta,
                )
                await conn.execute(
                    "INSERT INTO xp_events(user_id, kind, delta_xp, delta_points, meta) VALUES ($1,'transfer_in',0,$2,$3)",
                    to_user,
                    amount,
                    meta,
                )
                fp = await conn.fetchval("SELECT points FROM xp_stats WHERE user_id=$1", from_user)
                tp = await conn.fetchval("SELECT points FROM xp_stats WHERE user_id=$1", to_user)
                return {"from": int(fp), "to": int(tp)}

    @staticmethod
    async def claim_daily(
        pool: asyncpg.Pool | None,
        user_id: int,
        *,
        base_reward: int,
        streak_bonus: int = 0,
        cooldown_hours: int = 24,
        max_streak_bonus_days: int = 7,
    ) -> dict[str, Any]:
        """Atomically grant the daily reward if the cooldown has elapsed.

        Returns one of:
          {'claimed': True,  'reward': int, 'streak': int, 'points': int}
          {'claimed': False, 'retry_after': <seconds:int>, 'points': int}

        The whole read-decide-write happens under ``FOR UPDATE`` so two clicks in
        the same second cannot both pay out. Streak grows while claims stay within
        2× the cooldown window, otherwise it resets to 1.
        """
        if pool is None:
            raise RuntimeError("Databáze není dostupná")
        cooldown_secs = cooldown_hours * 3600
        async with pool.acquire() as conn:
            async with conn.transaction():
                await EconomyQueries._ensure_row(conn, user_id)
                row = await conn.fetchrow(
                    "SELECT points, daily_last_claim, daily_streak FROM xp_stats WHERE user_id=$1 FOR UPDATE",
                    user_id,
                )
                now = await conn.fetchval("SELECT now()")
                last = row["daily_last_claim"]
                if last is not None:
                    elapsed = (now - last).total_seconds()
                    if elapsed < cooldown_secs:
                        return {
                            "claimed": False,
                            "retry_after": int(cooldown_secs - elapsed),
                            "points": int(row["points"]),
                        }
                    # If they claimed within 2× window keep the streak, else reset.
                    streak = (int(row["daily_streak"]) + 1) if elapsed <= 2 * cooldown_secs else 1
                else:
                    streak = 1
                bonus_days = min(streak, max_streak_bonus_days) - 1
                reward = base_reward + streak_bonus * max(0, bonus_days)
                await conn.execute(
                    """
                    UPDATE xp_stats
                       SET points = points + $2,
                           daily_last_claim = now(),
                           daily_streak = $3,
                           last_updated = now()
                     WHERE user_id = $1
                    """,
                    user_id,
                    reward,
                    streak,
                )
                await conn.execute(
                    "INSERT INTO xp_events(user_id, kind, delta_xp, delta_points, meta) VALUES ($1,'daily',0,$2,$3)",
                    user_id,
                    reward,
                    f"streak={streak}",
                )
                new_points = await conn.fetchval(
                    "SELECT points FROM xp_stats WHERE user_id=$1", user_id
                )
                return {
                    "claimed": True,
                    "reward": reward,
                    "streak": streak,
                    "points": int(new_points),
                }


class LotteryQueries:
    """Persistent lottery state so the pool and tickets survive a restart.

    A single in-flight round is identified by round_id (always 1). When a round
    is drawn, tickets are cleared and the (possibly carried-over) pool is kept.
    All methods tolerate ``pool is None`` gracefully (no-op / empty) so the bot
    keeps running even when the DB is unavailable.
    """

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS lottery_state(
              round_id INT PRIMARY KEY,
              pool BIGINT NOT NULL DEFAULT 0,
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
            )
            await conn.execute(
                """
            CREATE TABLE IF NOT EXISTS lottery_tickets(
              round_id INT NOT NULL,
              user_id BIGINT NOT NULL,
              tickets BIGINT NOT NULL DEFAULT 0,
              PRIMARY KEY (round_id, user_id)
            );
            """
            )
            await conn.execute(
                """
            INSERT INTO lottery_state(round_id, pool) VALUES (1, 0)
            ON CONFLICT (round_id) DO NOTHING
            """
            )

    @staticmethod
    async def load_state(pool: asyncpg.Pool | None) -> dict[str, Any]:
        """Return {'pool': int, 'tickets': {user_id: count}}. Empty if no DB."""
        if pool is None:
            return {"pool": 0, "tickets": {}}
        async with pool.acquire() as conn:
            srow = await conn.fetchrow("SELECT pool FROM lottery_state WHERE round_id=1")
            trows = await conn.fetch(
                "SELECT user_id, tickets FROM lottery_tickets WHERE round_id=1 AND tickets > 0"
            )
        return {
            "pool": int(srow["pool"]) if srow else 0,
            "tickets": {int(r["user_id"]): int(r["tickets"]) for r in trows},
        }

    @staticmethod
    async def add_tickets(
        pool: asyncpg.Pool | None, user_id: int, tickets: int, cost: int
    ) -> None:
        """Atomically add tickets for a user and grow the pool by `cost`."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                INSERT INTO lottery_state(round_id, pool) VALUES (1, $1)
                ON CONFLICT (round_id)
                DO UPDATE SET pool = lottery_state.pool + $1, updated_at = now()
                """,
                    cost,
                )
                await conn.execute(
                    """
                INSERT INTO lottery_tickets(round_id, user_id, tickets) VALUES (1, $1, $2)
                ON CONFLICT (round_id, user_id)
                DO UPDATE SET tickets = lottery_tickets.tickets + $2
                """,
                    user_id,
                    tickets,
                )

    @staticmethod
    async def reset_round(pool: asyncpg.Pool | None, carry: int) -> None:
        """Clear all tickets and set the pool to the carried-over amount."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM lottery_tickets WHERE round_id=1")
                await conn.execute(
                    "UPDATE lottery_state SET pool=$1, updated_at=now() WHERE round_id=1",
                    carry,
                )