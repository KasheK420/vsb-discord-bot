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

import hashlib
import json
import logging
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from bot.utils.daily18_rating import (
    LEARNABLE_TAGS,
    LEARNING_WINDOW_DAYS,
    Daily18Post,
    LearningProfile,
    VoteSummary,
    validate_vote,
)
from bot.utils.daily18_redgifs import REDGIFS_POLICIES
from bot.utils.daily18_submissions import (
    QueueSource,
    SubmissionCreateResult,
    SubmissionCreateStatus,
    SubmissionRecord,
    SubmissionRetentionResult,
    SubmissionSource,
    SubmissionStatus,
)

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
SCHEMA_MIGRATION_LOCK_ID = 18_018_001
RETENTION_LOCK_ID = 18_018_090
SUBMISSION_CLEANUP_LOCK_ID = 18_018_091
SUBMISSION_PAGE_MAX = 25


class Daily18Connection(Protocol):
    """Minimal async database boundary used by the Daily18 query layer."""

    async def execute(self, query: str, *args: object) -> Any: ...

    async def fetch(self, query: str, *args: object) -> Any: ...

    async def fetchrow(self, query: str, *args: object) -> Any: ...

    async def fetchval(self, query: str, *args: object) -> Any: ...

    def transaction(self, *args: object, **kwargs: object) -> Any: ...


class Daily18Pool(Protocol):
    """Pool boundary; concrete asyncpg types remain an application dependency."""

    def acquire(self) -> Any: ...


class _BorrowedConnectionPool:
    """Expose one already-borrowed connection to the legacy-shaped DDL body."""

    def __init__(self, conn: Daily18Connection):
        self._conn = conn

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Daily18Connection]:
        yield self._conn


@asynccontextmanager
async def _schema_section() -> AsyncIterator[None]:
    """Keep the existing DDL grouping without opening a nested savepoint."""
    yield


def _catalog_definition(value: str | None) -> str:
    if value is None:
        return ""
    normalized = value.replace("public.", "").replace('"', "")
    normalized = re.sub(r"\s+", " ", normalized).strip().rstrip(";")
    return normalized.casefold().replace(" using btree", "")


async def _ensure_named_constraint(
    conn: Daily18Connection,
    *,
    table: str,
    name: str,
    definition: str,
) -> None:
    """Converge an owned constraint from its catalog definition, never its name alone."""
    current = await conn.fetchval(
        "SELECT pg_get_constraintdef(oid, true) FROM pg_constraint "
        "WHERE conrelid=$1::regclass AND conname=$2",
        table,
        name,
    )
    if _catalog_definition(current) == _catalog_definition(definition):
        return
    await conn.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
    await conn.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition}")


async def _ensure_named_index(
    conn: Daily18Connection,
    *,
    name: str,
    create_sql: str,
) -> None:
    """Converge an owned index only when pg_get_indexdef differs."""
    current = await conn.fetchval(
        "SELECT pg_get_indexdef(indexrelid) FROM pg_index WHERE indexrelid=to_regclass($1)",
        name,
    )
    if _catalog_definition(current) == _catalog_definition(create_sql):
        return
    await conn.execute(f"DROP INDEX IF EXISTS {name}")
    await conn.execute(create_sql)


def _affected_rows(command: str) -> int:
    try:
        return int(command.rsplit(" ", 1)[-1])
    except (AttributeError, ValueError):
        return 0


def _advisory_key(namespace: str, *parts: object) -> int:
    payload = "\x1f".join((namespace, *(str(part) for part in parts))).encode()
    return int.from_bytes(hashlib.blake2b(payload, digest_size=8).digest(), "big", signed=True)


def _submission_record(row: Any) -> SubmissionRecord:
    raw_tags = row["tags"]
    if isinstance(raw_tags, str):
        raw_tags = json.loads(raw_tags)
    return SubmissionRecord(
        id=int(row["id"]),
        guild_id=int(row["guild_id"]),
        submitter_id=(int(row["submitter_id"]) if row["submitter_id"] is not None else None),
        feed=str(row["feed"]),
        source_kind=str(row["source_kind"]),
        source_id=str(row["source_id"]),
        canonical_url=str(row["canonical_url"]),
        tags=tuple(str(tag) for tag in raw_tags),
        note=row["note"],
        status=SubmissionStatus(str(row["status"])),
        reviewer_id=(int(row["reviewer_id"]) if row["reviewer_id"] is not None else None),
        review_reason=row["review_reason"],
        created_at=row["created_at"],
        reviewed_at=row["reviewed_at"],
        used_at=row["used_at"],
        used_message_id=(
            int(row["used_message_id"]) if row["used_message_id"] is not None else None
        ),
    )


class Daily18Queries:
    @staticmethod
    async def ensure_schema(pool: Daily18Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn, conn.transaction():
            await conn.fetchval("SELECT pg_advisory_xact_lock($1)", SCHEMA_MIGRATION_LOCK_ID)
            await Daily18Queries._ensure_schema_locked(_BorrowedConnectionPool(conn))

    @staticmethod
    async def _ensure_schema_locked(pool: Daily18Pool) -> None:
        """Converge every Daily18 object while the caller holds one migration transaction."""
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily18_state(
              feed         TEXT PRIMARY KEY,
              last_posted  DATE,
              paused       BOOLEAN NOT NULL DEFAULT FALSE,
              updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            await conn.execute("LOCK TABLE daily18_state IN ACCESS EXCLUSIVE MODE")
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
            await conn.execute("LOCK TABLE daily18_seen IN ACCESS EXCLUSIVE MODE")
            await _ensure_named_index(
                conn,
                name="daily18_seen_cas",
                create_sql="CREATE INDEX daily18_seen_cas ON daily18_seen(seen_at)",
            )
            # All daily18_posts convergence work shares one dedicated
            # transaction. The advisory lock serializes independent bot
            # processes before CREATE/ALTER, and the first table operation
            # after CREATE takes the strongest lock once (never weak->strong).
            async with _schema_section():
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
                  CONSTRAINT daily18_posts_source_kind_check
                    CHECK (source_kind IN ('automatic', 'submission')),
                  CONSTRAINT daily18_posts_submission_query_check
                    CHECK (source_kind <> 'submission' OR query IS NULL),
                  CONSTRAINT daily18_posts_tags_array_check
                    CHECK (jsonb_typeof(tags) = 'array'),
                  CONSTRAINT daily18_posts_rating_likes_check CHECK (rating_likes >= 0),
                  CONSTRAINT daily18_posts_rating_dislikes_check CHECK (rating_dislikes >= 0)
                );
                """)
                await conn.execute("LOCK TABLE daily18_posts IN ACCESS EXCLUSIVE MODE")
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
                    await conn.execute(
                        f"ALTER TABLE daily18_posts ALTER COLUMN {column} SET NOT NULL;"
                    )
                for column in ("guild_id", "channel_id", "feed", "source_kind", "media_key"):
                    await conn.execute(
                        f"ALTER TABLE daily18_posts ALTER COLUMN {column} DROP DEFAULT;"
                    )
                # Task 8 had no canonical post-origin constraint. Normalize
                # only the legacy representation before making checks strict.
                await conn.execute("""
                UPDATE daily18_posts
                SET source_kind = CASE
                  WHEN submission_id IS NOT NULL THEN 'submission'
                  ELSE 'automatic'
                END
                WHERE source_kind NOT IN ('automatic', 'submission')
                """)
                await conn.execute(
                    "UPDATE daily18_posts SET query = NULL WHERE source_kind = 'submission'"
                )
                # Recreate these owned names to repair a partial/incorrect
                # deployment too. Table-qualified operations cannot affect
                # equally named constraints elsewhere.
                await conn.execute(
                    "ALTER TABLE daily18_posts DROP CONSTRAINT IF EXISTS "
                    "daily18_posts_source_kind_check"
                )
                await conn.execute(
                    "ALTER TABLE daily18_posts ADD CONSTRAINT daily18_posts_source_kind_check "
                    "CHECK (source_kind IN ('automatic', 'submission'))"
                )
                await conn.execute(
                    "ALTER TABLE daily18_posts DROP CONSTRAINT IF EXISTS "
                    "daily18_posts_submission_query_check"
                )
                await conn.execute(
                    "ALTER TABLE daily18_posts ADD CONSTRAINT daily18_posts_submission_query_check "
                    "CHECK (source_kind <> 'submission' OR query IS NULL)"
                )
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
                for name, definition in (
                    (
                        "daily18_posts_feed_check",
                        "CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime'))",
                    ),
                    ("daily18_posts_tags_array_check", "CHECK (jsonb_typeof(tags) = 'array')"),
                    ("daily18_posts_rating_likes_check", "CHECK (rating_likes >= 0)"),
                    ("daily18_posts_rating_dislikes_check", "CHECK (rating_dislikes >= 0)"),
                ):
                    await _ensure_named_constraint(
                        conn,
                        table="daily18_posts",
                        name=name,
                        definition=definition,
                    )
                await _ensure_named_index(
                    conn,
                    name="daily18_posts_scope",
                    create_sql=(
                        "CREATE INDEX daily18_posts_scope "
                        "ON daily18_posts(guild_id, channel_id, message_id)"
                    ),
                )
                await _ensure_named_index(
                    conn,
                    name="daily18_posts_posted_at",
                    create_sql="CREATE INDEX daily18_posts_posted_at ON daily18_posts(posted_at)",
                )
                await _ensure_named_index(
                    conn,
                    name="daily18_posts_learning_scope",
                    create_sql=(
                        "CREATE INDEX daily18_posts_learning_scope "
                        "ON daily18_posts(guild_id, feed, posted_at DESC)"
                    ),
                )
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
            await conn.execute("LOCK TABLE daily18_votes IN ACCESS EXCLUSIVE MODE")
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
            for name, definition in (
                ("daily18_votes_pkey", "PRIMARY KEY (message_id, user_id)"),
                ("daily18_votes_vote_check", "CHECK (vote IN (-1, 1))"),
                (
                    "daily18_votes_message_id_fkey",
                    "FOREIGN KEY (message_id) REFERENCES daily18_posts(message_id) ON DELETE CASCADE",
                ),
            ):
                await _ensure_named_constraint(
                    conn,
                    table="daily18_votes",
                    name=name,
                    definition=definition,
                )
            await _ensure_named_index(
                conn,
                name="daily18_votes_updated_at",
                create_sql="CREATE INDEX daily18_votes_updated_at ON daily18_votes(updated_at)",
            )
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily18_learning_state (
              guild_id BIGINT NOT NULL,
              feed TEXT NOT NULL,
              frozen BOOLEAN NOT NULL DEFAULT FALSE,
              updated_by BIGINT,
              updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              PRIMARY KEY (guild_id, feed)
            )
            """)
            await conn.execute("LOCK TABLE daily18_learning_state IN ACCESS EXCLUSIVE MODE")
            for statement in (
                "ALTER TABLE daily18_learning_state ADD COLUMN IF NOT EXISTS guild_id BIGINT NOT NULL DEFAULT 0;",
                "ALTER TABLE daily18_learning_state ADD COLUMN IF NOT EXISTS feed TEXT NOT NULL DEFAULT 'holka';",
                "ALTER TABLE daily18_learning_state ADD COLUMN IF NOT EXISTS frozen BOOLEAN NOT NULL DEFAULT FALSE;",
                "ALTER TABLE daily18_learning_state ADD COLUMN IF NOT EXISTS updated_by BIGINT;",
                "ALTER TABLE daily18_learning_state ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();",
            ):
                await conn.execute(statement)
            for column in ("guild_id", "feed", "frozen", "updated_at"):
                await conn.execute(
                    f"ALTER TABLE daily18_learning_state ALTER COLUMN {column} SET NOT NULL;"
                )
            for column in ("guild_id", "feed"):
                await conn.execute(
                    f"ALTER TABLE daily18_learning_state ALTER COLUMN {column} DROP DEFAULT;"
                )
            await conn.execute("""
            DO $$
            BEGIN
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'daily18_learning_state'::regclass AND contype = 'p'
              ) THEN
                ALTER TABLE daily18_learning_state
                  ADD CONSTRAINT daily18_learning_state_pkey PRIMARY KEY (guild_id, feed);
              END IF;
            END $$;
            """)
            await _ensure_named_constraint(
                conn,
                table="daily18_learning_state",
                name="daily18_learning_state_pkey",
                definition="PRIMARY KEY (guild_id, feed)",
            )
            await _ensure_named_index(
                conn,
                name="daily18_votes_learning_latest",
                create_sql=(
                    "CREATE INDEX daily18_votes_learning_latest "
                    "ON daily18_votes(message_id, eligible_for_learning, updated_at DESC, user_id)"
                ),
            )
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS daily18_submissions(
              id               BIGSERIAL PRIMARY KEY,
              guild_id         BIGINT NOT NULL,
              submitter_id     BIGINT,
              feed             TEXT NOT NULL,
              source_kind      TEXT NOT NULL,
              source_id        TEXT NOT NULL,
              canonical_url    TEXT NOT NULL,
              tags             JSONB NOT NULL,
              note             TEXT,
              status           TEXT NOT NULL,
              reviewer_id      BIGINT,
              review_reason    TEXT,
              created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
              reviewed_at      TIMESTAMPTZ,
              used_at          TIMESTAMPTZ,
              used_message_id  BIGINT,
              CONSTRAINT daily18_submissions_status_check
                CHECK (status IN ('pending', 'approved', 'rejected', 'used')),
              CONSTRAINT daily18_submissions_feed_check
                CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime')),
              CONSTRAINT daily18_submissions_tags_array_check
                CHECK (jsonb_typeof(tags) = 'array')
            );
            """)
            await conn.execute("LOCK TABLE daily18_submissions IN ACCESS EXCLUSIVE MODE")
            for statement in (
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS id BIGSERIAL;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS guild_id BIGINT NOT NULL DEFAULT 0;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS submitter_id BIGINT;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS feed TEXT NOT NULL DEFAULT 'anime';",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS source_kind TEXT NOT NULL DEFAULT 'legacy';",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS source_id TEXT NOT NULL DEFAULT 'legacy';",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS canonical_url TEXT NOT NULL DEFAULT 'https://invalid.invalid/';",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS tags JSONB NOT NULL DEFAULT '[]'::jsonb;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS note TEXT;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'rejected';",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS reviewer_id BIGINT;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS review_reason TEXT;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS used_at TIMESTAMPTZ;",
                "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS used_message_id BIGINT;",
            ):
                await conn.execute(statement)
            for column in (
                "id",
                "guild_id",
                "feed",
                "source_kind",
                "source_id",
                "canonical_url",
                "tags",
                "status",
                "created_at",
            ):
                await conn.execute(
                    f"ALTER TABLE daily18_submissions ALTER COLUMN {column} SET NOT NULL;"
                )
            for column in ("guild_id", "feed", "source_kind", "source_id", "canonical_url"):
                await conn.execute(
                    f"ALTER TABLE daily18_submissions ALTER COLUMN {column} DROP DEFAULT;"
                )
            await conn.execute("""
            DO $$
            BEGIN
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'daily18_submissions'::regclass AND contype = 'p'
              ) THEN
                ALTER TABLE daily18_submissions ADD CONSTRAINT daily18_submissions_pkey
                  PRIMARY KEY (id);
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_submissions_status_check'
                  AND conrelid = 'daily18_submissions'::regclass
              ) THEN
                ALTER TABLE daily18_submissions
                  ADD CONSTRAINT daily18_submissions_status_check
                  CHECK (status IN ('pending', 'approved', 'rejected', 'used'));
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_submissions_feed_check'
                  AND conrelid = 'daily18_submissions'::regclass
              ) THEN
                ALTER TABLE daily18_submissions
                  ADD CONSTRAINT daily18_submissions_feed_check
                  CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime'));
              END IF;
              IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily18_submissions_tags_array_check'
                  AND conrelid = 'daily18_submissions'::regclass
              ) THEN
                ALTER TABLE daily18_submissions
                  ADD CONSTRAINT daily18_submissions_tags_array_check
                  CHECK (jsonb_typeof(tags) = 'array');
              END IF;
            END $$;
            """)
            for name, definition in (
                ("daily18_submissions_pkey", "PRIMARY KEY (id)"),
                (
                    "daily18_submissions_status_check",
                    "CHECK (status IN ('pending', 'approved', 'rejected', 'used'))",
                ),
                (
                    "daily18_submissions_feed_check",
                    "CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime'))",
                ),
                (
                    "daily18_submissions_tags_array_check",
                    "CHECK (jsonb_typeof(tags) = 'array')",
                ),
            ):
                await _ensure_named_constraint(
                    conn,
                    table="daily18_submissions",
                    name=name,
                    definition=definition,
                )
            await _ensure_named_index(
                conn,
                name="daily18_submissions_source_unique",
                create_sql=(
                    "CREATE UNIQUE INDEX daily18_submissions_source_unique "
                    "ON daily18_submissions(guild_id, source_kind, source_id)"
                ),
            )
            await _ensure_named_index(
                conn,
                name="daily18_submissions_pending_queue",
                create_sql=(
                    "CREATE INDEX daily18_submissions_pending_queue "
                    "ON daily18_submissions(guild_id, feed, status, created_at, id)"
                ),
            )
            await _ensure_named_index(
                conn,
                name="daily18_submissions_submitter_rate",
                create_sql=(
                    "CREATE INDEX daily18_submissions_submitter_rate "
                    "ON daily18_submissions(guild_id, submitter_id, created_at)"
                ),
            )

    @staticmethod
    async def stav(pool: Daily18Pool | None, feed: str) -> tuple[date | None, bool]:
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
    async def stav_na_conn(conn: Daily18Connection, feed: str) -> tuple[date | None, bool]:
        """Na caller-owned spojení znovu načte stav pod post advisory lockem."""
        row = await conn.fetchrow(
            "SELECT last_posted, paused FROM daily18_state WHERE feed=$1", feed
        )
        if row is None:
            return None, False
        return row["last_posted"], bool(row["paused"])

    @staticmethod
    async def videne_globalne(conn: Daily18Connection, prefix: str) -> set[str]:
        """Vrati klice se zadanym LIKE prefixem napric vsemi feedy."""
        rows = await conn.fetch("SELECT klic FROM daily18_seen WHERE klic LIKE $1", prefix)
        return {row["klic"] for row in rows}

    @staticmethod
    async def videne_pro_feed(conn: Daily18Connection, feed: str) -> set[str]:
        """Vrátí dedup klíče jednoho feedu na caller-owned spojení."""
        rows = await conn.fetch("SELECT klic FROM daily18_seen WHERE feed=$1", feed)
        return {row["klic"] for row in rows}

    @staticmethod
    async def nahled_poradi(conn: Daily18Connection, feed: str) -> int:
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
        pool: Daily18Pool | None,
    ) -> AsyncIterator[Daily18Connection]:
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
    @asynccontextmanager
    async def submission_cleanup_lock(
        pool: Daily18Pool | None,
    ) -> AsyncIterator[Daily18Connection | None]:
        """Acquire a dedicated session lock, or yield ``None`` when another bot owns it."""
        if pool is None:
            yield None
            return
        async with pool.acquire() as conn:
            acquired = await conn.fetchval(
                "SELECT pg_try_advisory_lock($1)", SUBMISSION_CLEANUP_LOCK_ID
            )
            if not acquired:
                yield None
                return
            try:
                yield conn
            finally:
                await conn.execute("SELECT pg_advisory_unlock($1)", SUBMISSION_CLEANUP_LOCK_ID)

    @staticmethod
    async def zapis_uspesny_post(
        conn: Daily18Connection,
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
        if (submission_id is None) == (source_kind == "submission"):
            raise ValueError("daily18 source_kind a submission_id nejsou konzistentni")
        if source_kind == "submission" and query is not None:
            raise ValueError("daily18 submission nesmí mít learning query")
        async with conn.transaction():
            if submission_id is not None:
                transition = await conn.fetchrow(
                    """
                    UPDATE daily18_submissions
                    SET status='used', used_at=NOW(), used_message_id=$3
                    WHERE guild_id=$1 AND id=$2 AND status='approved'
                    RETURNING feed, source_kind, source_id, submitter_id
                    """,
                    guild_id,
                    submission_id,
                    message_id,
                )
                if transition is None:
                    raise RuntimeError("daily18 submission uz neni schvalena")
                expected_key = f"{transition['source_kind']}:{transition['source_id']}"
                if (
                    transition["feed"] != feed
                    or transition["submitter_id"] != submitter_id
                    or expected_key != media_key
                ):
                    raise RuntimeError("daily18 submission neodpovida pripravenemu postu")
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
    async def vytvor_navrh(
        pool: Daily18Pool | None,
        *,
        guild_id: int,
        submitter_id: int,
        source: SubmissionSource,
        tags: Sequence[str],
        note: str | None,
        now: datetime | None = None,
    ) -> SubmissionCreateResult:
        if pool is None:
            raise RuntimeError("daily18 navrh vyzaduje databazovy pool")
        current_time = now or datetime.now(UTC)
        lock_keys = sorted(
            (
                _advisory_key("daily18-submitter", guild_id, submitter_id),
                _advisory_key("daily18-source", guild_id, source.source_kind, source.source_id),
            )
        )
        normalized_tags = sorted({str(tag).strip() for tag in tags if str(tag).strip()})
        async with pool.acquire() as conn, conn.transaction():
            for lock_key in lock_keys:
                await conn.fetchval("SELECT pg_advisory_xact_lock($1)", lock_key)
            pending = await conn.fetchval(
                """
                SELECT COUNT(*) FROM daily18_submissions
                WHERE guild_id=$1 AND submitter_id=$2 AND status = 'pending'
                """,
                guild_id,
                submitter_id,
            )
            if int(pending or 0) >= 3:
                return SubmissionCreateResult(SubmissionCreateStatus.PENDING_LIMIT)
            recent = await conn.fetchval(
                """
                SELECT COUNT(*) FROM daily18_submissions
                WHERE guild_id=$1 AND submitter_id=$2
                  AND created_at >= $3 - INTERVAL '24 hours'
                """,
                guild_id,
                submitter_id,
                current_time,
            )
            if int(recent or 0) >= 5:
                return SubmissionCreateResult(SubmissionCreateStatus.RATE_LIMIT)
            try:
                row = await conn.fetchrow(
                    """
                    INSERT INTO daily18_submissions(
                      guild_id, submitter_id, feed, source_kind, source_id,
                      canonical_url, tags, note, status, created_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, 'pending', $9)
                    RETURNING id
                    """,
                    guild_id,
                    submitter_id,
                    source.feed,
                    source.source_kind,
                    source.source_id,
                    source.canonical_url,
                    json.dumps(normalized_tags, ensure_ascii=False),
                    note,
                    current_time,
                )
            except Exception as error:
                if getattr(error, "sqlstate", None) == "23505":
                    return SubmissionCreateResult(SubmissionCreateStatus.DUPLICATE)
                raise
            if row is None:
                raise RuntimeError("daily18 navrh nebyl vytvoren")
            return SubmissionCreateResult(SubmissionCreateStatus.CREATED, int(row["id"]))

    @staticmethod
    async def cekajici_navrhy(
        pool: Daily18Pool | None,
        *,
        guild_id: int,
        feed: str,
        limit: int = 10,
        offset: int = 0,
    ) -> list[SubmissionRecord]:
        if pool is None:
            return []
        bounded_limit = min(SUBMISSION_PAGE_MAX, max(1, int(limit)))
        bounded_offset = max(0, int(offset))
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM daily18_submissions
                WHERE guild_id=$1 AND feed=$2 AND status='pending'
                ORDER BY created_at, id
                LIMIT $3 OFFSET $4
                """,
                guild_id,
                feed,
                bounded_limit,
                bounded_offset,
            )
        return [_submission_record(row) for row in rows]

    @staticmethod
    async def nacti_navrh(
        pool: Daily18Pool | None,
        *,
        guild_id: int,
        submission_id: int,
    ) -> SubmissionRecord | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM daily18_submissions WHERE guild_id=$1 AND id=$2",
                guild_id,
                submission_id,
            )
        return _submission_record(row) if row is not None else None

    @staticmethod
    async def rozhodni_navrh(
        pool: Daily18Pool | None,
        *,
        guild_id: int,
        submission_id: int,
        reviewer_id: int,
        approve: bool,
        reason: str | None,
    ) -> SubmissionRecord | None:
        if pool is None:
            raise RuntimeError("daily18 review vyzaduje databazovy pool")
        status = SubmissionStatus.APPROVED if approve else SubmissionStatus.REJECTED
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                UPDATE daily18_submissions
                SET reviewer_id=$3, status=$4, review_reason=$5, reviewed_at=NOW()
                WHERE guild_id=$1 AND id=$2 AND status='pending'
                RETURNING *
                """,
                guild_id,
                submission_id,
                reviewer_id,
                status.value,
                reason,
            )
        return _submission_record(row) if row is not None else None

    @staticmethod
    async def dalsi_schvaleny(
        conn: Daily18Connection,
        *,
        guild_id: int,
        feed: str,
        exclude_ids: Sequence[int] = (),
    ) -> SubmissionRecord | None:
        if exclude_ids:
            row = await conn.fetchrow(
                """
                SELECT * FROM daily18_submissions
                WHERE guild_id=$1 AND feed=$2 AND status='approved'
                  AND NOT (id = ANY($3::bigint[]))
                ORDER BY reviewed_at, created_at, id
                LIMIT 1
                """,
                guild_id,
                feed,
                list(exclude_ids),
            )
        else:
            row = await conn.fetchrow(
                """
                SELECT * FROM daily18_submissions
                WHERE guild_id=$1 AND feed=$2 AND status='approved'
                ORDER BY reviewed_at, created_at, id
                LIMIT 1
                """,
                guild_id,
                feed,
            )
        return _submission_record(row) if row is not None else None

    @staticmethod
    async def systemove_odmitni(
        conn: Daily18Connection,
        *,
        guild_id: int,
        submission_id: int,
        reason: str,
    ) -> bool:
        result = await conn.execute(
            """
            UPDATE daily18_submissions
            SET status='rejected', review_reason=$3, reviewed_at=NOW()
            WHERE guild_id=$1 AND id=$2 AND status='approved'
            """,
            guild_id,
            submission_id,
            reason[:300],
        )
        return _affected_rows(result) == 1

    @staticmethod
    async def posledni_source(
        conn: Daily18Connection,
        *,
        guild_id: int,
        feed: str,
    ) -> QueueSource | None:
        value = await conn.fetchval(
            """
            SELECT source_kind FROM daily18_posts
            WHERE guild_id=$1 AND feed=$2
            ORDER BY posted_at DESC, message_id DESC
            LIMIT 1
            """,
            guild_id,
            feed,
        )
        if value == QueueSource.QUEUE.value:
            return QueueSource.QUEUE
        if value is not None:
            return QueueSource.AUTO
        return None

    @staticmethod
    async def anonymizuj_navrhy(
        conn: Daily18Connection,
        *,
        now: datetime | None = None,
    ) -> SubmissionRetentionResult:
        current_time = now or datetime.now(UTC)
        async with conn.transaction():
            # Lock order is cleanup-session lock -> POST_LOCK_ID. Posting only
            # takes POST_LOCK_ID, so expiry cannot revoke an approved row from
            # selection through the post-success conditional transition.
            await conn.fetchval("SELECT pg_advisory_xact_lock($1)", POST_LOCK_ID)
            commands = [
                await conn.execute(
                    """
                    UPDATE daily18_submissions
                    SET status='rejected', review_reason='expired', reviewed_at=$1
                    WHERE status='pending'
                      AND created_at <= $1 - INTERVAL '30 days'
                    """,
                    current_time,
                ),
                await conn.execute(
                    """
                    UPDATE daily18_submissions
                    SET status='rejected', review_reason='expired', reviewed_at=$1
                    WHERE status='approved'
                      AND COALESCE(reviewed_at, created_at) <= $1 - INTERVAL '90 days'
                    """,
                    current_time,
                ),
                await conn.execute(
                    """
                    UPDATE daily18_submissions
                    SET submitter_id=NULL, reviewer_id=NULL, note=NULL, review_reason=NULL
                    WHERE status='rejected'
                      AND reviewed_at <= $1 - INTERVAL '30 days'
                      AND (submitter_id IS NOT NULL OR reviewer_id IS NOT NULL
                           OR note IS NOT NULL OR review_reason IS NOT NULL)
                    """,
                    current_time,
                ),
                await conn.execute(
                    """
                    UPDATE daily18_submissions
                    SET submitter_id=NULL, reviewer_id=NULL, note=NULL, review_reason=NULL
                    WHERE status='used'
                      AND used_at <= $1 - INTERVAL '180 days'
                      AND (submitter_id IS NOT NULL OR reviewer_id IS NOT NULL
                           OR note IS NOT NULL OR review_reason IS NOT NULL)
                    """,
                    current_time,
                ),
                await conn.execute(
                    """
                    UPDATE daily18_posts AS post
                    SET submitter_id=NULL
                    FROM daily18_submissions AS submission
                    WHERE post.submission_id=submission.id
                      AND submission.status='used'
                      AND submission.used_at <= $1 - INTERVAL '180 days'
                      AND post.submitter_id IS NOT NULL
                    """,
                    current_time,
                ),
            ]
        counts = [_affected_rows(command) for command in commands]
        return SubmissionRetentionResult(*counts)

    @staticmethod
    async def nacti_post(
        pool: Daily18Pool | None,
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
        pool: Daily18Pool | None,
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
        pool: Daily18Pool | None,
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
    async def nacti_learning_profile(
        conn: Daily18Connection | None,
        guild_id: int,
        feed: str,
        now: datetime,
    ) -> LearningProfile:
        """Return only 90-day, eligible, latest-per-voter aggregates for one feed."""
        if conn is None or feed not in REDGIFS_POLICIES or feed not in LEARNABLE_TAGS:
            return LearningProfile.neutral(feed, frozen=True)
        policy = REDGIFS_POLICIES[feed]
        # READ COMMITTED would take a fresh snapshot for every aggregate query.
        # The profile must instead describe one immutable selection instant.
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            state = await conn.fetchrow(
                "SELECT frozen FROM daily18_learning_state WHERE guild_id=$1 AND feed=$2",
                guild_id,
                feed,
            )
            frozen = bool(state["frozen"]) if state is not None else False
            eligible_vote_count = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM daily18_votes AS vote
                JOIN daily18_posts AS post ON post.message_id = vote.message_id
                WHERE vote.eligible_for_learning = TRUE
                  AND post.guild_id = $1 AND post.feed = $2
                  AND post.posted_at >= $3 - INTERVAL '90 days'
                """,
                guild_id,
                feed,
                now,
            )
            query_rows = await conn.fetch(
                """
                WITH latest_query_votes AS (
                  SELECT DISTINCT ON (vote.user_id, post.guild_id, post.feed, post.query)
                    post.query, vote.vote
                  FROM daily18_votes AS vote
                  JOIN daily18_posts AS post ON post.message_id = vote.message_id
                  WHERE vote.eligible_for_learning = TRUE
                    AND post.guild_id = $1 AND post.feed = $2
                    AND post.posted_at >= $3 - INTERVAL '90 days'
                    AND post.query IS NOT NULL
                    AND post.source_kind = 'automatic'
                  ORDER BY vote.user_id, post.guild_id, post.feed, post.query,
                           vote.updated_at DESC, vote.message_id DESC
                )
                SELECT query,
                  COUNT(*) FILTER (WHERE vote = 1)::int AS likes,
                  COUNT(*) FILTER (WHERE vote = -1)::int AS dislikes
                FROM latest_query_votes
                GROUP BY query
                """,
                guild_id,
                feed,
                now,
            )
            tag_rows = await conn.fetch(
                """
                WITH latest_tag_votes AS (
                  SELECT DISTINCT ON (vote.user_id, post.guild_id, post.feed, tag.value)
                    tag.value AS tag, vote.user_id, vote.vote
                  FROM daily18_votes AS vote
                  JOIN daily18_posts AS post ON post.message_id = vote.message_id
                  CROSS JOIN LATERAL jsonb_array_elements_text(post.tags) AS tag(value)
                  WHERE vote.eligible_for_learning = TRUE
                    AND post.guild_id = $1 AND post.feed = $2
                    AND post.posted_at >= $3 - INTERVAL '90 days'
                    AND tag.value = ANY($4::text[])
                  ORDER BY vote.user_id, post.guild_id, post.feed, tag.value,
                           vote.updated_at DESC, vote.message_id DESC
                )
                SELECT tag,
                  COUNT(*) FILTER (WHERE vote = 1)::int AS likes,
                  COUNT(*) FILTER (WHERE vote = -1)::int AS dislikes,
                  COUNT(DISTINCT user_id)::int AS voters
                FROM latest_tag_votes
                GROUP BY tag
                """,
                guild_id,
                feed,
                now,
                sorted(LEARNABLE_TAGS[feed]),
            )
        return LearningProfile.from_aggregates(
            feed,
            configured_queries=tuple(rule.query for rule in policy.rules),
            query_rows=query_rows,
            tag_rows=tag_rows,
            eligible_vote_count=eligible_vote_count,
            frozen=frozen,
        )

    @staticmethod
    async def nastav_learning_frozen(
        conn: Daily18Connection | None,
        *,
        guild_id: int,
        feed: str,
        frozen: bool,
        updated_by: int,
    ) -> None:
        """Persist an admin's freeze switch with an atomic, restart-safe upsert."""
        if conn is None:
            raise RuntimeError("daily18 learning vyžaduje databázové spojení")
        if feed not in LEARNABLE_TAGS or not isinstance(frozen, bool):
            raise ValueError("neplatný learning feed nebo stav")
        await conn.execute(
            """
            INSERT INTO daily18_learning_state(guild_id, feed, frozen, updated_by)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (guild_id, feed) DO UPDATE
            SET frozen=EXCLUDED.frozen, updated_by=EXCLUDED.updated_by, updated_at=NOW()
            """,
            guild_id,
            feed,
            frozen,
            updated_by,
        )

    @staticmethod
    async def nastav_pauzu(pool: Daily18Pool | None, feed: str, pauza: bool) -> None:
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
    async def uklid(pool: Daily18Pool | None) -> int:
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
