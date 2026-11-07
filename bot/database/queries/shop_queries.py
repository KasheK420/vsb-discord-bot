# bot/database/queries/shop_queries.py
#
# A purchase is ONE transaction: lock the item -> lock the wallet -> deduct points
# -> decrease stock -> write the order. Points used to be deducted separately in
# the cog (EconomyQueries.spend_points) and the order was created by a second,
# independent statement; when that second step failed (DB outage, bot restart),
# the user lost the points and got nothing — and the compensating "refund" in the
# cog failed for the same reason as the step it was meant to fix. That is why the
# point deduction lives here, inside the transaction that already holds the lock
# on the item.
from __future__ import annotations

from typing import Any

import asyncpg

from bot.database.queries.economy_queries import EconomyQueries


class ShopError(ValueError):
    """Base for expected (user-facing) purchase failures.

    Inherits from ValueError so callers that have been catching ValueError keep
    working; the specific subclasses let the cog send a clear message instead of
    a generic error."""


class ItemNotFound(ShopError):
    pass


class InsufficientStock(ShopError):
    pass


class InsufficientPoints(ShopError):
    pass


class ShopQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS shop_items(
              id BIGSERIAL PRIMARY KEY,
              name TEXT NOT NULL,
              price INT NOT NULL CHECK (price >= 0),
              stock INT NOT NULL DEFAULT 0,
              description TEXT,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
              updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS shop_orders(
              id BIGSERIAL PRIMARY KEY,
              user_id BIGINT NOT NULL,
              item_id BIGINT NOT NULL REFERENCES shop_items(id),
              qty INT NOT NULL CHECK (qty > 0),
              total_price INT NOT NULL,
              created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_shop_orders_user_at ON shop_orders(user_id, created_at desc);"
            )

    @staticmethod
    async def add_item(
        pool: asyncpg.Pool | None, name: str, price: int, stock: int, description: str | None
    ) -> int:
        if pool is None:
            raise RuntimeError("Databáze není dostupná")
        if price < 0 or stock < 0:
            raise ValueError("price/stock must be >= 0")
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
            INSERT INTO shop_items(name, price, stock, description)
            VALUES ($1,$2,$3,$4) RETURNING id
            """,
                name,
                price,
                stock,
                description,
            )
            return int(row["id"])

    @staticmethod
    async def list_items(pool: asyncpg.Pool | None) -> list[dict[str, Any]]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id,name,price,stock,description FROM shop_items ORDER BY id asc"
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def get_item(pool: asyncpg.Pool | None, item_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT id,name,price,stock,description FROM shop_items WHERE id=$1", item_id
            )
        return dict(row) if row else None

    @staticmethod
    async def purchase(
        pool: asyncpg.Pool | None,
        user_id: int,
        item_id: int,
        qty: int,
        *,
        meta: str | None = None,
    ) -> dict[str, Any]:
        """Atomically pay the points and create the order — either both or nothing.

        In a single transaction:
          1. ``SELECT ... FOR UPDATE`` on the item — price and stock are read under
             the lock, so two concurrent buyers cannot sell the same unit twice
             or pay a price that changed in the meantime,
          2. ``SELECT points ... FOR UPDATE`` on the wallet — the balance check and
             the deduction cannot be interleaved with another purchase (no
             double-spend),
          3. point deduction + a row in ``xp_events``,
          4. stock decrease and the order INSERT.

        Locks are always taken in the order item -> wallet, so two concurrent
        purchases cannot deadlock. If any step fails, the transaction rolls back
        and the user has exactly the same points and stock as before the attempt —
        there is nothing to refund.

        Raises ``ItemNotFound`` / ``InsufficientStock`` / ``InsufficientPoints``
        (all subclasses of ``ValueError``) for expected failures, ``RuntimeError``
        when the DB is unavailable.
        """
        if qty <= 0:
            raise ValueError("qty must be > 0")
        if pool is None:
            raise RuntimeError("Databáze není dostupná")
        async with pool.acquire() as conn, conn.transaction():
            item = await conn.fetchrow(
                "SELECT id,name,price,stock FROM shop_items WHERE id=$1 FOR UPDATE", item_id
            )
            if not item:
                raise ItemNotFound("Item not found")
            if item["stock"] < qty:
                raise InsufficientStock("Insufficient stock")
            total = int(item["price"]) * qty

            # --- payment (formerly a separate transaction in the cog) ---
            await EconomyQueries._ensure_row(conn, user_id)
            wallet = await conn.fetchrow(
                "SELECT points FROM xp_stats WHERE user_id=$1 FOR UPDATE", user_id
            )
            balance = int(wallet["points"]) if wallet else 0
            if balance < total:
                raise InsufficientPoints("Insufficient points")
            await conn.execute(
                "UPDATE xp_stats SET points = points - $2, last_updated = now() WHERE user_id=$1",
                user_id,
                total,
            )
            await conn.execute(
                """
                INSERT INTO xp_events(user_id, kind, delta_xp, delta_points, meta)
                VALUES ($1,'shop_buy',0,$2,$3)
                """,
                user_id,
                -total,
                meta or f"shop:buy:item#{item_id}x{qty}",
            )

            # --- goods ---
            await conn.execute(
                "UPDATE shop_items SET stock = stock - $2, updated_at=now() WHERE id=$1",
                item_id,
                qty,
            )
            row = await conn.fetchrow(
                """
                INSERT INTO shop_orders(user_id,item_id,qty,total_price)
                VALUES ($1,$2,$3,$4) RETURNING id
                """,
                user_id,
                item_id,
                qty,
                total,
            )
            order_id = int(row["id"])
            return {
                "order_id": order_id,
                "item": dict(item),
                "qty": qty,
                "total": total,
                "points_left": balance - total,
            }
