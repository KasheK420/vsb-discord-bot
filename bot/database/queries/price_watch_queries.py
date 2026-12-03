"""Guild-scoped price watches and durable, conservative delivery claims."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any, cast

import asyncpg  # type: ignore[import-untyped]

Row = dict[str, Any]


def _row(row: Any) -> Row | None:
    if row is None:
        return None
    result = dict(row)
    for key in ("rule", "offers", "payload"):
        if isinstance(result.get(key), str):
            result[key] = json.loads(result[key])
    return result


class PriceWatchQueries:
    """Static SQL helpers for products, subscriptions, snapshots and delivery claims."""

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            raise RuntimeError("Price-watch database unavailable")
        await pool.execute("""
            CREATE TABLE IF NOT EXISTS price_products (
              id bigserial PRIMARY KEY, guild_id bigint NOT NULL, owner_id bigint NOT NULL,
              title text NOT NULL, url text NOT NULL, public boolean NOT NULL DEFAULT false,
              enabled boolean NOT NULL DEFAULT true, rule jsonb NOT NULL DEFAULT '{}',
              UNIQUE(guild_id,owner_id,url));
            CREATE TABLE IF NOT EXISTS price_subscriptions (
              id bigserial PRIMARY KEY, guild_id bigint NOT NULL, user_id bigint NOT NULL,
              product_id bigint NOT NULL REFERENCES price_products(id), rule jsonb NOT NULL,
              enabled boolean NOT NULL DEFAULT true, last_error text,
              UNIQUE(guild_id,user_id,product_id));
            CREATE TABLE IF NOT EXISTS price_snapshots (
              product_id bigint PRIMARY KEY REFERENCES price_products(id),
              offers jsonb NOT NULL DEFAULT '[]', checked_at timestamptz, error text);
            CREATE TABLE IF NOT EXISTS price_daily_prices (
              product_id bigint NOT NULL REFERENCES price_products(id),
              comparison_key text NOT NULL, day date NOT NULL, price numeric NOT NULL CHECK(price>0),
              payload jsonb NOT NULL, PRIMARY KEY(product_id,comparison_key,day));
            CREATE TABLE IF NOT EXISTS price_deliveries (
              id bigserial PRIMARY KEY, guild_id bigint NOT NULL, product_id bigint NOT NULL,
              recipient_id bigint NOT NULL, campaign text NOT NULL, offer_key text NOT NULL,
              price numeric NOT NULL CHECK(price>0), payload jsonb NOT NULL,
              status text NOT NULL CHECK(status IN ('sending','sent','failed','uncertain')),
              claimed_at timestamptz NOT NULL DEFAULT now(), message_id bigint,
              attempts int NOT NULL DEFAULT 1, error text, reviewed_at timestamptz,
              UNIQUE(guild_id,product_id,recipient_id,offer_key));
            CREATE INDEX IF NOT EXISTS price_delivery_campaign_idx
              ON price_deliveries(guild_id,product_id,recipient_id,campaign);
            ALTER TABLE price_deliveries ADD COLUMN IF NOT EXISTS reviewed_at timestamptz;
        """)

    @staticmethod
    async def add_product(
        pool: asyncpg.Pool,
        guild_id: int,
        owner_id: int,
        title: str,
        url: str,
        *,
        public: bool = False,
        rule: Row | None = None,
    ) -> Row:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"price-products:{guild_id}"
            )
            found = await conn.fetchrow(
                "SELECT * FROM price_products WHERE guild_id=$1 AND owner_id=$2 AND url=$3",
                guild_id,
                owner_id,
                url,
            )
            if found:
                return cast(Row, _row(found))
            if owner_id:
                count = await conn.fetchval(
                    "SELECT count(*) FROM price_products WHERE guild_id=$1 AND owner_id=$2 AND enabled",
                    guild_id,
                    owner_id,
                )
                if count >= 5:
                    raise ValueError("Nejvýše 5 vlastních produktů na osobu.")
            count = await conn.fetchval(
                "SELECT count(*) FROM price_products WHERE guild_id=$1 AND enabled", guild_id
            )
            if count >= 50:
                raise ValueError("Na serveru je už 50 sledovaných produktů.")
            return cast(
                Row,
                _row(
                    await conn.fetchrow(
                        """INSERT INTO price_products(guild_id,owner_id,title,url,public,rule)
                 VALUES($1,$2,$3,$4,$5,$6::jsonb) RETURNING *""",
                        guild_id,
                        owner_id,
                        title[:120],
                        url,
                        public,
                        json.dumps(rule or {}),
                    )
                ),
            )

    @staticmethod
    async def products(pool: asyncpg.Pool, guild_id: int, user_id: int | None = None) -> list[Row]:
        rows = await pool.fetch(
            """SELECT * FROM price_products WHERE guild_id=$1 AND enabled
             AND ($2::bigint IS NULL OR public OR owner_id=$2) ORDER BY id""",
            guild_id,
            user_id,
        )
        return [cast(Row, _row(r)) for r in rows]

    @staticmethod
    async def create_watch(
        pool: asyncpg.Pool,
        guild_id: int,
        user_id: int,
        title: str,
        url: str,
        rule: Row,
        offers: list[Row],
        *,
        public: bool = False,
    ) -> tuple[Row, Row | None]:
        """Persist a validated watch and its first successful source snapshot together."""
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"price-products:{guild_id}"
            )
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                f"price-watch:{guild_id}:{user_id}",
            )
            product = None
            if not public:
                product = _row(
                    await conn.fetchrow(
                        """SELECT p.* FROM price_products p JOIN price_subscriptions s
                        ON s.product_id=p.id WHERE p.guild_id=$1 AND s.guild_id=$1
                        AND s.user_id=$2 AND p.url=$3 AND s.enabled AND p.enabled
                        AND (p.public OR p.owner_id=$2) ORDER BY p.public DESC,s.id LIMIT 1""",
                        guild_id,
                        user_id,
                        url,
                    )
                )
            if product is None:
                product = _row(
                    await conn.fetchrow(
                        """SELECT * FROM price_products WHERE guild_id=$1 AND url=$2
                        AND public AND enabled ORDER BY id LIMIT 1""",
                        guild_id,
                        url,
                    )
                )
            if public and product is not None and product["owner_id"] == 0:
                raise ValueError("Vestavěný produkt nastav přes /prices-admin settings.")
            if product is None:
                product = _row(
                    await conn.fetchrow(
                        "SELECT * FROM price_products WHERE guild_id=$1 AND owner_id=$2 AND url=$3",
                        guild_id,
                        user_id,
                        url,
                    )
                )
            if product is None or not product["enabled"]:
                count = await conn.fetchval(
                    "SELECT count(*) FROM price_products WHERE guild_id=$1 AND owner_id=$2 AND enabled",
                    guild_id,
                    user_id,
                )
                if user_id and count >= 5:
                    raise ValueError("Nejvýše 5 vlastních produktů na osobu.")
                count = await conn.fetchval(
                    "SELECT count(*) FROM price_products WHERE guild_id=$1 AND enabled", guild_id
                )
                if count >= 50:
                    raise ValueError("Na serveru je už 50 sledovaných produktů.")
                product = _row(
                    await conn.fetchrow(
                        """INSERT INTO price_products(guild_id,owner_id,title,url,public,rule)
                        VALUES($1,$2,$3,$4,$5,$6::jsonb)
                        ON CONFLICT(guild_id,owner_id,url) DO UPDATE SET enabled=true,public=$5
                        RETURNING *""",
                        guild_id,
                        user_id,
                        title[:120],
                        url,
                        public,
                        json.dumps(rule if public else {}),
                    )
                )
            assert product is not None
            subscription = None
            if public:
                product = cast(
                    Row,
                    _row(
                        await conn.fetchrow(
                            "UPDATE price_products SET public=true,rule=$2::jsonb WHERE id=$1 RETURNING *",
                            product["id"],
                            json.dumps(rule),
                        )
                    ),
                )
            else:
                exists = await conn.fetchval(
                    "SELECT id FROM price_subscriptions WHERE guild_id=$1 AND user_id=$2 AND product_id=$3 AND enabled",
                    guild_id,
                    user_id,
                    product["id"],
                )
                count = await conn.fetchval(
                    "SELECT count(*) FROM price_subscriptions WHERE guild_id=$1 AND user_id=$2 AND enabled",
                    guild_id,
                    user_id,
                )
                if not exists and count >= 5:
                    raise ValueError("Nejvýše 5 osobních hlídačů.")
                subscription = _row(
                    await conn.fetchrow(
                        """INSERT INTO price_subscriptions(guild_id,user_id,product_id,rule)
                        VALUES($1,$2,$3,$4::jsonb) ON CONFLICT(guild_id,user_id,product_id)
                        DO UPDATE SET rule=EXCLUDED.rule,enabled=true,last_error=NULL RETURNING *""",
                        guild_id,
                        user_id,
                        product["id"],
                        json.dumps(rule),
                    )
                )
            await conn.execute(
                """INSERT INTO price_snapshots(product_id,offers,checked_at)
                VALUES($1,$2::jsonb,now()) ON CONFLICT(product_id) DO UPDATE
                SET offers=EXCLUDED.offers,checked_at=EXCLUDED.checked_at,error=NULL""",
                product["id"],
                json.dumps(offers),
            )
            return product, subscription

    @staticmethod
    async def product(
        pool: asyncpg.Pool, guild_id: int, user_id: int, product_id: int
    ) -> Row | None:
        return _row(
            await pool.fetchrow(
                """SELECT * FROM price_products WHERE id=$1 AND guild_id=$2
             AND enabled AND (public OR owner_id=$3)""",
                product_id,
                guild_id,
                user_id,
            )
        )

    @staticmethod
    async def promote(
        pool: asyncpg.Pool, guild_id: int, product_id: int, public: bool, rule: Row
    ) -> Row | None:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))", f"price-products:{guild_id}"
            )
            product = await conn.fetchrow(
                "SELECT * FROM price_products WHERE id=$1 AND guild_id=$2", product_id, guild_id
            )
            if product is None:
                return None
            if public:
                duplicate = await conn.fetchval(
                    """SELECT id FROM price_products WHERE guild_id=$1 AND url=$2
                    AND public AND enabled AND id<>$3 LIMIT 1""",
                    guild_id,
                    product["url"],
                    product_id,
                )
                if duplicate is not None:
                    raise ValueError("Tato URL už má veřejné sledování; použij existující produkt.")
            return _row(
                await conn.fetchrow(
                    """UPDATE price_products SET public=$3,rule=$4::jsonb
                    WHERE id=$1 AND guild_id=$2 RETURNING *""",
                    product_id,
                    guild_id,
                    public,
                    json.dumps(rule),
                )
            )

    @staticmethod
    async def subscribe(
        pool: asyncpg.Pool, guild_id: int, user_id: int, product_id: int, rule: Row
    ) -> Row:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                f"price-watch:{guild_id}:{user_id}",
            )
            product = await conn.fetchval(
                """SELECT id FROM price_products WHERE id=$1 AND guild_id=$2
                AND enabled AND (public OR owner_id=$3)""",
                product_id,
                guild_id,
                user_id,
            )
            if product is None:
                raise ValueError("Produkt není dostupný.")
            exists = await conn.fetchval(
                "SELECT id FROM price_subscriptions WHERE guild_id=$1 AND user_id=$2 AND product_id=$3 AND enabled",
                guild_id,
                user_id,
                product_id,
            )
            count = await conn.fetchval(
                "SELECT count(*) FROM price_subscriptions WHERE guild_id=$1 AND user_id=$2 AND enabled",
                guild_id,
                user_id,
            )
            if not exists and count >= 5:
                raise ValueError("Nejvýše 5 osobních hlídačů.")
            return cast(
                Row,
                _row(
                    await conn.fetchrow(
                        """INSERT INTO price_subscriptions(guild_id,user_id,product_id,rule)
                VALUES($1,$2,$3,$4::jsonb) ON CONFLICT(guild_id,user_id,product_id)
                DO UPDATE SET rule=EXCLUDED.rule,enabled=true,last_error=NULL RETURNING *""",
                        guild_id,
                        user_id,
                        product_id,
                        json.dumps(rule),
                    )
                ),
            )

    @staticmethod
    async def subscriptions(
        pool: asyncpg.Pool,
        guild_id: int,
        *,
        user_id: int | None = None,
        product_id: int | None = None,
    ) -> list[Row]:
        return [
            cast(Row, _row(r))
            for r in await pool.fetch(
                """SELECT s.*,p.title FROM price_subscriptions s
            JOIN price_products p ON p.id=s.product_id WHERE s.guild_id=$1 AND s.enabled AND p.enabled
            AND ($2::bigint IS NULL OR s.user_id=$2) AND ($3::bigint IS NULL OR s.product_id=$3)
            AND (p.public OR p.owner_id=s.user_id) ORDER BY s.id""",
                guild_id,
                user_id,
                product_id,
            )
        ]

    @staticmethod
    async def cancel(pool: asyncpg.Pool, guild_id: int, user_id: int, subscription_id: int) -> bool:
        return bool(
            await pool.fetchval(
                """UPDATE price_subscriptions SET enabled=false
            WHERE id=$1 AND guild_id=$2 AND user_id=$3 RETURNING id""",
                subscription_id,
                guild_id,
                user_id,
            )
        )

    @staticmethod
    async def delivery_error(pool: asyncpg.Pool, subscription_id: int, error: str | None) -> None:
        await pool.execute(
            "UPDATE price_subscriptions SET last_error=$2 WHERE id=$1", subscription_id, error
        )

    @staticmethod
    async def snapshot(pool: asyncpg.Pool, product_id: int, offers: list[Row]) -> None:
        await pool.execute(
            """INSERT INTO price_snapshots(product_id,offers,checked_at)
            VALUES($1,$2::jsonb,now()) ON CONFLICT(product_id) DO UPDATE
            SET offers=EXCLUDED.offers,checked_at=EXCLUDED.checked_at,error=NULL""",
            product_id,
            json.dumps(offers),
        )

    @staticmethod
    async def source_error(pool: asyncpg.Pool, product_id: int, error: str) -> None:
        await pool.execute(
            """INSERT INTO price_snapshots(product_id,error) VALUES($1,$2)
            ON CONFLICT(product_id) DO UPDATE SET error=EXCLUDED.error""",
            product_id,
            error[:200],
        )

    @staticmethod
    async def get_snapshot(pool: asyncpg.Pool, product_id: int) -> Row | None:
        return _row(
            await pool.fetchrow("SELECT * FROM price_snapshots WHERE product_id=$1", product_id)
        )

    @staticmethod
    async def observe(
        pool: asyncpg.Pool, product_id: int, key: str, day: date, price: Decimal | str, payload: Row
    ) -> None:
        await pool.execute(
            """INSERT INTO price_daily_prices VALUES($1,$2,$3,$4,$5::jsonb)
            ON CONFLICT(product_id,comparison_key,day) DO UPDATE SET price=EXCLUDED.price,payload=EXCLUDED.payload
            WHERE EXCLUDED.price < price_daily_prices.price""",
            product_id,
            key,
            day,
            Decimal(price),
            json.dumps(payload),
        )

    @staticmethod
    async def history(pool: asyncpg.Pool, product_id: int, today: date) -> list[Row]:
        return [
            cast(Row, _row(r))
            for r in await pool.fetch(
                """SELECT * FROM price_daily_prices
            WHERE product_id=$1 AND day >= $2::date-30 AND day < $2 ORDER BY day""",
                product_id,
                today,
            )
        ]

    @staticmethod
    async def claim(
        pool: asyncpg.Pool,
        guild_id: int,
        product_id: int,
        recipient_id: int,
        campaign: str,
        key: str,
        price: Decimal | str,
        payload: Row,
    ) -> Row | None:
        async with pool.acquire() as conn, conn.transaction():
            lock = f"price-send:{guild_id}:{product_id}:{recipient_id}:{campaign}"
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", lock)
            await conn.execute(
                "UPDATE price_deliveries SET status='uncertain',error='Expired send claim' WHERE guild_id=$1 AND product_id=$2 AND recipient_id=$3 AND campaign=$4 AND status='sending' AND claimed_at<now()-interval '2 minutes'",
                guild_id,
                product_id,
                recipient_id,
                campaign,
            )
            blocked = await conn.fetchval(
                """SELECT id FROM price_deliveries WHERE guild_id=$1 AND product_id=$2
                AND recipient_id=$3 AND campaign=$4 AND (status IN ('sending','uncertain')
                OR (status='sent' AND price <= $5)) LIMIT 1""",
                guild_id,
                product_id,
                recipient_id,
                campaign,
                Decimal(price),
            )
            if blocked:
                return None
            return _row(
                await conn.fetchrow(
                    """INSERT INTO price_deliveries
                (guild_id,product_id,recipient_id,campaign,offer_key,price,payload,status)
                VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,'sending')
                ON CONFLICT(guild_id,product_id,recipient_id,offer_key) DO UPDATE
                SET status='sending',claimed_at=now(),attempts=price_deliveries.attempts+1,error=NULL,payload=EXCLUDED.payload
                WHERE price_deliveries.status='failed' AND price_deliveries.attempts<3 RETURNING *""",
                    guild_id,
                    product_id,
                    recipient_id,
                    campaign,
                    key,
                    Decimal(price),
                    json.dumps(payload),
                )
            )

    @staticmethod
    async def finish(
        pool: asyncpg.Pool,
        delivery_id: int,
        status: str,
        *,
        message_id: int | None = None,
        error: str | None = None,
    ) -> None:
        if status not in ("sent", "failed", "uncertain"):
            raise ValueError("Invalid delivery state")
        await pool.execute(
            "UPDATE price_deliveries SET status=$2,message_id=$3,error=$4 WHERE id=$1 AND status IN ('sending','uncertain')",
            delivery_id,
            status,
            message_id,
            error,
        )

    @staticmethod
    async def uncertain(pool: asyncpg.Pool, guild_id: int) -> list[Row]:
        await pool.execute(
            "UPDATE price_deliveries SET status='uncertain',error='Expired send claim' WHERE guild_id=$1 AND status='sending' AND claimed_at<now()-interval '2 minutes'",
            guild_id,
        )
        return [
            cast(Row, _row(r))
            for r in await pool.fetch(
                "SELECT * FROM price_deliveries WHERE guild_id=$1 AND status='uncertain' ORDER BY reviewed_at NULLS FIRST,id LIMIT 50",
                guild_id,
            )
        ]

    @staticmethod
    async def reviewed(pool: asyncpg.Pool, delivery_id: int, error: str) -> None:
        await pool.execute(
            "UPDATE price_deliveries SET reviewed_at=now(),error=$2 WHERE id=$1 AND status='uncertain'",
            delivery_id,
            error,
        )
