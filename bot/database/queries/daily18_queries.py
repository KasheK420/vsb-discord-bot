# bot/database/queries/daily18_queries.py
#
# Stav denních příspěvků do 18+ místností: co už bylo posláno a kdy naposledy.
#
# Obojí musí přežít restart. Kdyby to leželo v paměti, každé nasazení (a
# Watchtower nasazuje klidně několikrát denně) by zapomnělo, že se dnes už
# posílalo, a kanál by dostal několik příspěvků za sebou. To je přesně ten druh
# chyby, které si nikdo nevšimne jako chyby — vypadá to jako „bot dneska
# nějak spamuje".
#
# Každá metoda snese ``pool is None``. Bez databáze se prostě nic nepošle, což
# je správný směr selhání: raději mlčet než posílat neprověřený obsah nebo
# dokola to samé.
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date

import asyncpg

logger = logging.getLogger(__name__)

#: Jak dlouho si pamatujeme, co jsme poslali.
#:
#: Rok proto, že „holka dne" se opakovat nemá ani po delší době, a řádek stojí
#: pár desítek bajtů. Bez úklidu by tabulka rostla donekonečna a nikdo by si
#: toho nevšiml, dokud by nedošlo místo.
HISTORIE_DNI = 365

# Jeden zamek pro celou sekvenci vyber -> Discord send -> DB commit. Je
# session-level, proto jej post_lock drzi na jednom vyhrazenem spojeni.
POST_LOCK_ID = 18_018_018


class Daily18Queries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily18_state(
              feed         TEXT PRIMARY KEY,
              last_posted  DATE,
              paused       BOOLEAN NOT NULL DEFAULT FALSE,
              updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            # Pořadové číslo příspěvku. Přidává se zvlášť přes ALTER, protože
            # `CREATE TABLE IF NOT EXISTS` na existující tabulce nic neudělá —
            # je idempotentní, ale ne konvergentní, takže nový sloupec by se
            # na běžícím serveru nikdy neobjevil.
            await conn.execute(
                "ALTER TABLE daily18_state ADD COLUMN IF NOT EXISTS poradi INT NOT NULL DEFAULT 0;"
            )
            await conn.execute(
                "ALTER TABLE daily18_state ADD COLUMN IF NOT EXISTS last_message_id BIGINT;"
            )
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily18_seen(
              feed     TEXT NOT NULL,
              klic     TEXT NOT NULL,
              seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
              PRIMARY KEY (feed, klic)
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS daily18_seen_cas ON daily18_seen(seen_at);"
            )

    @staticmethod
    async def stav(pool: asyncpg.Pool | None, feed: str) -> tuple[date | None, bool]:
        """(kdy naposledy, je pozastaveno). Bez DB se tváří jako pozastaveno."""
        if pool is None:
            return None, True
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT last_posted, paused FROM daily18_state WHERE feed=$1", feed
            )
        if row is None:
            return None, False
        return row["last_posted"], bool(row["paused"])

    @staticmethod
    async def stav_na_conn(conn: asyncpg.Connection, feed: str) -> tuple[date | None, bool]:
        """Na caller-owned spojení znovu načte stav pod post advisory lockem."""
        row = await conn.fetchrow(
            "SELECT last_posted, paused FROM daily18_state WHERE feed=$1", feed
        )
        if row is None:
            return None, False
        return row["last_posted"], bool(row["paused"])

    @staticmethod
    async def zapis_odeslani(pool: asyncpg.Pool | None, feed: str, den: date) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO daily18_state(feed, last_posted) VALUES ($1, $2)
                ON CONFLICT (feed) DO UPDATE
                  SET last_posted = EXCLUDED.last_posted, updated_at = now()
                """,
                feed,
                den,
            )

    @staticmethod
    async def dalsi_poradi(pool: asyncpg.Pool | None, feed: str) -> int:
        """Zvýší a vrátí pořadové číslo příspěvku.

        Číslo se zvyšuje **jen při skutečném odeslání**, ne při pokusu — jinak
        by v kanálu chyběla čísla po každém dni, kdy zdroj nic nevrátil, a
        vypadalo by to, že se příspěvky ztrácejí.

        Bez databáze vrací 0, což volající pozná a číslo neukáže. Vymyslet si ho
        by bylo horší než ho neuvést: dvakrát stejné číslo je matoucí víc než
        žádné.
        """
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO daily18_state(feed, poradi) VALUES ($1, 1)
                ON CONFLICT (feed) DO UPDATE
                  SET poradi = daily18_state.poradi + 1, updated_at = now()
                RETURNING poradi
                """,
                feed,
            )
        return int(row["poradi"]) if row else 0

    @staticmethod
    async def videne_globalne(conn: asyncpg.Connection, prefix: str) -> set[str]:
        """Vrati klice se zadanym LIKE prefixem napric vsemi feedy."""
        rows = await conn.fetch("SELECT klic FROM daily18_seen WHERE klic LIKE $1", prefix)
        return {row["klic"] for row in rows}

    @staticmethod
    async def videne_pro_feed(conn: asyncpg.Connection, feed: str) -> set[str]:
        """Vrátí dedup klíče jednoho feedu na caller-owned spojení."""
        rows = await conn.fetch("SELECT klic FROM daily18_seen WHERE feed=$1", feed)
        return {row["klic"] for row in rows}

    @staticmethod
    async def nahled_poradi(conn: asyncpg.Connection, feed: str) -> int:
        """Vrati dalsi poradi bez zmeny stavu."""
        poradi = await conn.fetchval(
            """
            SELECT COALESCE(
              (SELECT poradi FROM daily18_state WHERE feed=$1),
              0
            )
            """,
            feed,
        )
        return int(poradi or 0) + 1

    @staticmethod
    @asynccontextmanager
    async def post_lock(
        pool: asyncpg.Pool | None,
    ) -> AsyncIterator[asyncpg.Connection]:
        """Drzi session advisory lock na jednom vyhrazenem DB spojeni."""
        if pool is None:
            raise RuntimeError("daily18 post vyzaduje databazovy pool")

        async with pool.acquire() as conn:
            await conn.execute("SELECT pg_advisory_lock($1)", POST_LOCK_ID)
            try:
                yield conn
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1)", POST_LOCK_ID)

    @staticmethod
    async def zapis_uspesny_post(
        conn: asyncpg.Connection,
        *,
        feed: str,
        den: date,
        automaticky: bool,
        poradi: int,
        media_key: str,
        fact_key: str | None,
        message_id: int,
    ) -> bool:
        """Atomicky zapise stav az po uspesnem odeslani na Discord."""
        async with conn.transaction():
            await conn.execute(
                """
                INSERT INTO daily18_state(
                  feed, last_posted, poradi, last_message_id
                )
                VALUES ($1, CASE WHEN $3 THEN $2 ELSE NULL END, $4, $5)
                ON CONFLICT (feed) DO UPDATE SET
                  last_posted = CASE WHEN $3
                    THEN $2
                    ELSE daily18_state.last_posted
                  END,
                  poradi = $4,
                  last_message_id = $5,
                  updated_at = now()
                """,
                feed,
                den,
                automaticky,
                poradi,
                message_id,
            )

            for dedup_feed, klic in (
                (feed, media_key),
                ("__facts__", fact_key),
            ):
                if klic is None:
                    continue
                inserted = await conn.fetchrow(
                    """
                    INSERT INTO daily18_seen(feed, klic) VALUES ($1, $2)
                    ON CONFLICT DO NOTHING
                    RETURNING klic
                    """,
                    dedup_feed,
                    klic,
                )
                if inserted is None:
                    raise RuntimeError(f"daily18 dedup konflikt pro klic {klic!r}")

        return True

    @staticmethod
    async def nastav_pauzu(pool: asyncpg.Pool | None, feed: str, pauza: bool) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO daily18_state(feed, paused) VALUES ($1, $2)
                ON CONFLICT (feed) DO UPDATE
                  SET paused = EXCLUDED.paused, updated_at = now()
                """,
                feed,
                pauza,
            )

    @staticmethod
    async def videne(pool: asyncpg.Pool | None, feed: str) -> set[str]:
        if pool is None:
            return set()
        async with pool.acquire() as conn:
            rows = await conn.fetch("SELECT klic FROM daily18_seen WHERE feed=$1", feed)
        return {r["klic"] for r in rows}

    @staticmethod
    async def zapamatuj(pool: asyncpg.Pool | None, feed: str, klic: str) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO daily18_seen(feed, klic) VALUES ($1, $2)
                ON CONFLICT DO NOTHING
                """,
                feed,
                klic,
            )

    @staticmethod
    async def uklid(pool: asyncpg.Pool | None) -> int:
        """Zahodí záznamy starší než ``HISTORIE_DNI``. Vrací počet smazaných."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            res = await conn.execute(
                f"DELETE FROM daily18_seen WHERE seen_at < now() - INTERVAL '{HISTORIE_DNI} days'"
            )
        try:
            return int(res.rsplit(" ", 1)[-1])
        except ValueError:
            return 0
