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
# Read-only a cleanup helpery snesou ``pool is None``. Skutečný post a zápis
# hlasu databázi vyžadují a bez ní explicitně selžou; správný směr je raději
# nic neposlat/neuložit než vyrábět neautoritativní stav.
from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

import asyncpg

from bot.utils.daily18_rating import LEARNING_WINDOW_DAYS, Daily18Post, VoteSummary, validate_vote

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
RETENTION_LOCK_ID = 18_018_090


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
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily18_posts(
              message_id       BIGINT PRIMARY KEY,
              guild_id         BIGINT NOT NULL,
              channel_id       BIGINT NOT NULL,
              feed             TEXT NOT NULL,
              source_kind      TEXT NOT NULL,
              media_key        TEXT NOT NULL,
              query            TEXT,
              tags             JSONB NOT NULL,
              submitter_id     BIGINT,
              submission_id    BIGINT,
              rating_likes     INTEGER NOT NULL DEFAULT 0,
              rating_dislikes  INTEGER NOT NULL DEFAULT 0,
              posted_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              CONSTRAINT daily18_posts_feed_check
                CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime')),
              CONSTRAINT daily18_posts_tags_array_check
                CHECK (jsonb_typeof(tags) = 'array'),
              CONSTRAINT daily18_posts_rating_likes_check CHECK (rating_likes >= 0),
              CONSTRAINT daily18_posts_rating_dislikes_check CHECK (rating_dislikes >= 0)
            );
            """)
            # CREATE TABLE IF NOT EXISTS does not converge a partially deployed
            # table. These additive ALTERs make repeated startup repair every
            # Task 8 column without replacing or truncating existing data.
            for statement in (
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS message_id BIGINT;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS guild_id BIGINT NOT NULL DEFAULT 0;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS channel_id BIGINT NOT NULL DEFAULT 0;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS feed TEXT NOT NULL DEFAULT 'anime';",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS source_kind TEXT NOT NULL DEFAULT 'anime';",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS media_key TEXT NOT NULL DEFAULT 'legacy';",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS query TEXT;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS tags JSONB NOT NULL DEFAULT '[]'::jsonb;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS submitter_id BIGINT;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS submission_id BIGINT;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS rating_likes INTEGER NOT NULL DEFAULT 0;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS rating_dislikes INTEGER NOT NULL DEFAULT 0;",
                "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS posted_at TIMESTAMPTZ NOT NULL DEFAULT NOW();",
            ):
                await conn.execute(statement)
            for column in (
                "message_id",
                "guild_id",
                "channel_id",
                "feed",
                "source_kind",
                "media_key",
                "tags",
                "rating_likes",
                "rating_dislikes",
                "posted_at",
            ):
                await conn.execute(f"ALTER TABLE daily18_posts ALTER COLUMN {column} SET NOT NULL;")
            for column in ("guild_id", "channel_id", "feed", "source_kind", "media_key"):
                await conn.execute(f"ALTER TABLE daily18_posts ALTER COLUMN {column} DROP DEFAULT;")
            await conn.execute("""
            DO $$
            BEGIN
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'daily18_posts'::regclass AND contype = 'p'
              ) THEN
                ALTER TABLE daily18_posts
                  ADD CONSTRAINT daily18_posts_pkey PRIMARY KEY (message_id);
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_posts_feed_check'
                  AND conrelid = 'daily18_posts'::regclass
              ) THEN
                ALTER TABLE daily18_posts ADD CONSTRAINT daily18_posts_feed_check
                  CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime'));
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_posts_tags_array_check'
                  AND conrelid = 'daily18_posts'::regclass
              ) THEN
                ALTER TABLE daily18_posts ADD CONSTRAINT daily18_posts_tags_array_check
                  CHECK (jsonb_typeof(tags) = 'array');
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_posts_rating_likes_check'
                  AND conrelid = 'daily18_posts'::regclass
              ) THEN
                ALTER TABLE daily18_posts ADD CONSTRAINT daily18_posts_rating_likes_check
                  CHECK (rating_likes >= 0);
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_posts_rating_dislikes_check'
                  AND conrelid = 'daily18_posts'::regclass
              ) THEN
                ALTER TABLE daily18_posts
                  ADD CONSTRAINT daily18_posts_rating_dislikes_check
                  CHECK (rating_dislikes >= 0);
              END IF;
            END $$;
            """)
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily18_votes(
              message_id            BIGINT NOT NULL
                REFERENCES daily18_posts(message_id) ON DELETE CASCADE,
              user_id               BIGINT NOT NULL,
              vote                  SMALLINT NOT NULL CHECK (vote IN (-1, 1)),
              eligible_for_learning BOOLEAN NOT NULL,
              updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              PRIMARY KEY (message_id, user_id)
            );
            """)
            for statement in (
                "ALTER TABLE daily18_votes ADD COLUMN IF NOT EXISTS message_id BIGINT;",
                "ALTER TABLE daily18_votes ADD COLUMN IF NOT EXISTS user_id BIGINT;",
                "ALTER TABLE daily18_votes ADD COLUMN IF NOT EXISTS vote SMALLINT;",
                "ALTER TABLE daily18_votes ADD COLUMN IF NOT EXISTS eligible_for_learning BOOLEAN NOT NULL DEFAULT FALSE;",
                "ALTER TABLE daily18_votes ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();",
            ):
                await conn.execute(statement)
            for column in (
                "message_id",
                "user_id",
                "vote",
                "eligible_for_learning",
                "updated_at",
            ):
                await conn.execute(f"ALTER TABLE daily18_votes ALTER COLUMN {column} SET NOT NULL;")
            await conn.execute("""
            DO $$
            BEGIN
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'daily18_votes'::regclass AND contype = 'p'
              ) THEN
                ALTER TABLE daily18_votes ADD CONSTRAINT daily18_votes_pkey
                  PRIMARY KEY (message_id, user_id);
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_votes_vote_check'
                  AND conrelid = 'daily18_votes'::regclass
              ) THEN
                ALTER TABLE daily18_votes
                  ADD CONSTRAINT daily18_votes_vote_check CHECK (vote IN (-1, 1));
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_votes_message_id_fkey'
                  AND conrelid = 'daily18_votes'::regclass
              ) THEN
                ALTER TABLE daily18_votes
                  ADD CONSTRAINT daily18_votes_message_id_fkey
                  FOREIGN KEY (message_id) REFERENCES daily18_posts(message_id)
                  ON DELETE CASCADE;
              END IF;
            END $$;
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS daily18_posts_scope "
                "ON daily18_posts(guild_id, channel_id, message_id);"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS daily18_posts_posted_at " "ON daily18_posts(posted_at);"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS daily18_votes_updated_at "
                "ON daily18_votes(updated_at);"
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
        guild_id: int,
        channel_id: int,
        source_kind: str,
        query: str | None,
        tags: Sequence[str],
        submitter_id: int | None = None,
        submission_id: int | None = None,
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

            normalized_tags = sorted({str(tag).strip() for tag in tags if str(tag).strip()})
            await conn.execute(
                """
                INSERT INTO daily18_posts(
                  message_id, guild_id, channel_id, feed, source_kind,
                  media_key, query, tags, submitter_id, submission_id
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10)
                """,
                message_id,
                guild_id,
                channel_id,
                feed,
                source_kind,
                media_key,
                query,
                json.dumps(normalized_tags, ensure_ascii=False),
                submitter_id,
                submission_id,
            )

        return True

    @staticmethod
    async def nacti_post(
        pool: asyncpg.Pool | None,
        message_id: int,
    ) -> Daily18Post | None:
        """Read authoritative post scope, age and anonymous totals."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT message_id, guild_id, channel_id, posted_at,
                       rating_likes, rating_dislikes
                FROM daily18_posts
                WHERE message_id=$1
                """,
                message_id,
            )
        if row is None:
            return None
        return Daily18Post(
            message_id=int(row["message_id"]),
            guild_id=int(row["guild_id"]),
            channel_id=int(row["channel_id"]),
            posted_at=row["posted_at"],
            summary=VoteSummary(
                likes=int(row["rating_likes"]),
                dislikes=int(row["rating_dislikes"]),
            ),
        )

    @staticmethod
    async def prepni_hlas(
        pool: asyncpg.Pool | None,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        user_id: int,
        vote: int,
        eligible: bool,
        now: datetime | None = None,
    ) -> VoteSummary | None:
        """Serialize one user's latest-vote transition on the parent post row."""
        if pool is None:
            raise RuntimeError("daily18 hlasování vyžaduje databázový pool")
        vote = validate_vote(vote)
        if not isinstance(eligible, bool):
            raise ValueError("eligible musí být boolean")
        current_time = now or datetime.now(UTC)

        async with pool.acquire() as conn, conn.transaction():
            post = await conn.fetchrow(
                """
                SELECT message_id, guild_id, channel_id, posted_at,
                       rating_likes, rating_dislikes
                FROM daily18_posts
                WHERE message_id=$1
                FOR UPDATE
                """,
                message_id,
            )
            if post is None:
                return None
            if int(post["guild_id"]) != guild_id or int(post["channel_id"]) != channel_id:
                return None
            try:
                voting_closed = current_time >= post["posted_at"] + timedelta(
                    days=LEARNING_WINDOW_DAYS
                )
            except TypeError:
                return None
            if voting_closed:
                return None

            previous = await conn.fetchrow(
                """
                SELECT vote
                FROM daily18_votes
                WHERE message_id=$1 AND user_id=$2
                """,
                message_id,
                user_id,
            )
            previous_vote = int(previous["vote"]) if previous is not None else None
            like_delta = 0
            dislike_delta = 0

            if previous_vote is None:
                await conn.execute(
                    """
                    INSERT INTO daily18_votes(
                      message_id, user_id, vote, eligible_for_learning, updated_at
                    ) VALUES ($1, $2, $3, $4, $5)
                    """,
                    message_id,
                    user_id,
                    vote,
                    eligible,
                    current_time,
                )
                like_delta = 1 if vote == 1 else 0
                dislike_delta = 1 if vote == -1 else 0
            elif previous_vote == vote:
                await conn.execute(
                    "DELETE FROM daily18_votes WHERE message_id=$1 AND user_id=$2",
                    message_id,
                    user_id,
                )
                like_delta = -1 if vote == 1 else 0
                dislike_delta = -1 if vote == -1 else 0
            else:
                await conn.execute(
                    """
                    UPDATE daily18_votes
                    SET vote=$3, eligible_for_learning=$4, updated_at=$5
                    WHERE message_id=$1 AND user_id=$2
                    """,
                    message_id,
                    user_id,
                    vote,
                    eligible,
                    current_time,
                )
                like_delta = 1 if vote == 1 else -1
                dislike_delta = 1 if vote == -1 else -1

            aggregate = await conn.fetchrow(
                """
                UPDATE daily18_posts
                SET rating_likes = rating_likes + $2,
                    rating_dislikes = rating_dislikes + $3
                WHERE message_id=$1
                RETURNING rating_likes, rating_dislikes
                """,
                message_id,
                like_delta,
                dislike_delta,
            )
            if aggregate is None:
                raise RuntimeError("daily18 post zmizel během hlasovací transakce")
            return VoteSummary(
                likes=int(aggregate["rating_likes"]),
                dislikes=int(aggregate["rating_dislikes"]),
            )

    @staticmethod
    async def uklid_retenci(
        pool: asyncpg.Pool | None,
        *,
        now: datetime | None = None,
    ) -> int:
        """Delete expired voter identities while retaining anonymous post totals."""
        if pool is None:
            return 0
        current_time = now or datetime.now(UTC)
        async with pool.acquire() as conn, conn.transaction():
            acquired = await conn.fetchval(
                "SELECT pg_try_advisory_xact_lock($1)", RETENTION_LOCK_ID
            )
            if not acquired:
                return 0
            result = await conn.execute(
                """
                DELETE FROM daily18_votes AS vote
                USING daily18_posts AS post
                WHERE vote.message_id = post.message_id
                  AND post.posted_at <= $1 - INTERVAL '90 days'
                """,
                current_time,
            )
        try:
            return int(result.rsplit(" ", 1)[-1])
        except ValueError:
            return 0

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
