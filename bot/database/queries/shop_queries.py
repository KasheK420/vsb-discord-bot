# bot/database/queries/shop_queries.py
#
# Nákup je JEDNA transakce: zamkni položku -> zamkni peněženku -> strhni body ->
# sniž sklad -> zapiš objednávku. Dřív se body strhávaly zvlášť v cogu
# (EconomyQueries.spend_points) a objednávka se zakládala druhým, nezávislým
# příkazem; když ten druhý krok selhal (výpadek DB, restart bota), uživatel
# přišel o body a nedostal nic — a kompenzační "refund" v cogu selhal ze stejného
# důvodu jako krok, který měl napravit. Proto je odečet bodů tady, uvnitř
# transakce, která už stejně drží zámek na položce.
from __future__ import annotations

from typing import Any

import asyncpg

from bot.database.queries.economy_queries import EconomyQueries


class ShopError(ValueError):
    """Základ pro očekávaná (uživatelská) selhání nákupu.

    Dědí z ValueError, aby volající, kteří dosud chytali ValueError, fungovali
    dál; konkrétní podtřídy umožňují cogu poslat srozumitelnou hlášku místo
    generické chyby."""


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
        """Atomicky zaplať body a založ objednávku — buď obojí, nebo nic.

        V jedné transakci:
          1. ``SELECT ... FOR UPDATE`` na položce — cena i sklad se čtou pod
             zámkem, takže dva souběžní kupci nemůžou prodat stejný kus dvakrát
             ani zaplatit podle mezitím změněné ceny,
          2. ``SELECT points ... FOR UPDATE`` na peněžence — kontrola zůstatku a
             jeho stržení se nedají proložit druhým nákupem (žádné double-spend),
          3. odečet bodů + zápis do ``xp_events``,
          4. snížení skladu a INSERT objednávky.

        Zámky se berou vždy v pořadí položka -> peněženka, takže se dva souběžné
        nákupy nemůžou zaklínit. Selže-li kterýkoli krok, transakce se vrátí zpět
        a uživatel má body i sklad přesně jako před pokusem — není co refundovat.

        Vyhazuje ``ItemNotFound`` / ``InsufficientStock`` / ``InsufficientPoints``
        (vše podtřídy ``ValueError``) pro očekávaná selhání, ``RuntimeError``
        když DB není dostupná.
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

            # --- platba (dřív samostatná transakce v cogu) ---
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

            # --- zboží ---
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
