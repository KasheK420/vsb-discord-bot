from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest

from bot.database.queries.daily18_queries import Daily18Queries, _catalog_definition
from bot.utils.daily18_rating import VoteSummary
from bot.utils.daily18_submissions import (
    SubmissionCreateStatus,
    SubmissionRetentionResult,
    SubmissionSource,
    SubmissionStatus,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _ensure(pool) -> None:
    await Daily18Queries.ensure_schema(pool)


async def _close_schema_pool(pool: object, cleanup_errors: list[BaseException]) -> None:
    try:
        await pool.close()  # type: ignore[attr-defined]
    except BaseException as error:
        cleanup_errors.append(error)


async def _run_concurrent_schema_migrations(
    pg_url: str,
    *,
    pool_factory: Callable[..., Awaitable[object]] = asyncpg.create_pool,
    ensure_schema: Callable[[object], Awaitable[None]] = Daily18Queries.ensure_schema,
) -> None:
    """Run the competing migration on independent pools without leaking either.

    Register first_pool's finally before awaiting the second creation: a failed
    second create cannot strand the already-open pool. Cleanup never masks the
    operation that failed; without a primary failure, every cleanup error is
    preserved in an exception group.
    """
    first_pool = await pool_factory(
        pg_url,
        min_size=1,
        max_size=1,
        command_timeout=15,
        server_settings={"lock_timeout": "5s"},
    )
    second_pool: object | None = None
    primary: BaseException | None = None
    cleanup_errors: list[BaseException] = []
    try:
        second_pool = await pool_factory(
            pg_url,
            min_size=1,
            max_size=1,
            command_timeout=15,
            server_settings={"lock_timeout": "5s"},
        )
        for _ in range(3):
            await asyncio.wait_for(
                asyncio.gather(ensure_schema(first_pool), ensure_schema(second_pool)), timeout=15
            )
    except BaseException as error:
        primary = error
    finally:
        if second_pool is not None:
            await _close_schema_pool(second_pool, cleanup_errors)
        await _close_schema_pool(first_pool, cleanup_errors)

    if primary is not None:
        if cleanup_errors:
            cleanup_types = ", ".join(type(error).__name__ for error in cleanup_errors)
            primary.add_note(
                f"Daily18 schema pool cleanup failures ({len(cleanup_errors)}): {cleanup_types}"
            )
            primary.daily18_cleanup_errors = tuple(cleanup_errors)
        raise primary
    if len(cleanup_errors) == 1:
        raise cleanup_errors[0]
    if cleanup_errors:
        raise BaseExceptionGroup("Daily18 schema pool cleanup failures", cleanup_errors)


async def _learning_profile(pool, guild_id: int, feed: str, now: datetime):
    async with pool.acquire() as conn:
        return await Daily18Queries.nacti_learning_profile(conn, guild_id, feed, now)


async def _freeze_learning(pool, **kwargs) -> None:
    async with pool.acquire() as conn:
        await Daily18Queries.nastav_learning_frozen(conn, **kwargs)


async def _freeze_under_post_lock(pool, **kwargs) -> None:
    async with Daily18Queries.post_lock(pool) as conn:
        await Daily18Queries.nastav_learning_frozen(conn, **kwargs)


async def _post(pool, message_id: int, *, guild_id: int = 10, channel_id: int = 20) -> None:
    async with pool.acquire() as conn:
        await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="holka",
            den=date(2026, 8, 11),
            automaticky=True,
            poradi=message_id,
            media_key=f"redgifs:{message_id}",
            fact_key=None,
            message_id=message_id,
            guild_id=guild_id,
            channel_id=channel_id,
            source_kind="automatic",
            query="Solo Female",
            tags=("solo", "female", "solo"),
        )


def _catalog_ddl(value: str) -> str:
    return re.sub(r"\s+", " ", value.replace("public.", "")).strip().casefold()


async def _daily18_catalog(pool):
    async with pool.acquire() as conn:
        constraints = {
            row["conname"]: _catalog_ddl(row["definition"]) for row in await conn.fetch("""
                SELECT conname, pg_get_constraintdef(oid, true) AS definition
                FROM pg_constraint
                WHERE conrelid IN (
                  'daily18_state'::regclass,
                  'daily18_seen'::regclass,
                  'daily18_posts'::regclass,
                  'daily18_votes'::regclass,
                  'daily18_learning_state'::regclass,
                  'daily18_submissions'::regclass
                )
                """)
        }
        indexes = {row["name"]: _catalog_ddl(row["definition"]) for row in await conn.fetch("""
                SELECT indexrelid::regclass::text AS name,
                       pg_get_indexdef(indexrelid) AS definition
                FROM pg_index
                WHERE indrelid IN (
                  'daily18_state'::regclass,
                  'daily18_seen'::regclass,
                  'daily18_posts'::regclass,
                  'daily18_votes'::regclass,
                  'daily18_learning_state'::regclass,
                  'daily18_submissions'::regclass
                )
                """)}
    return constraints, indexes


async def _daily18_object_oids(pool):
    async with pool.acquire() as conn:
        constraints = {row["conname"]: row["oid"] for row in await conn.fetch("""
                SELECT conname, oid
                FROM pg_constraint
                WHERE conrelid IN (
                  'daily18_state'::regclass,
                  'daily18_seen'::regclass,
                  'daily18_posts'::regclass,
                  'daily18_votes'::regclass,
                  'daily18_learning_state'::regclass,
                  'daily18_submissions'::regclass
                )
                """)}
        indexes = {row["name"]: row["oid"] for row in await conn.fetch("""
                SELECT indexrelid::regclass::text AS name, indexrelid AS oid
                FROM pg_index
                WHERE indrelid IN (
                  'daily18_state'::regclass,
                  'daily18_seen'::regclass,
                  'daily18_posts'::regclass,
                  'daily18_votes'::regclass,
                  'daily18_learning_state'::regclass,
                  'daily18_submissions'::regclass
                )
                """)}
    return constraints, indexes


def _assert_canonical_daily18_catalog(constraints, indexes) -> None:
    expected_constraints = {
        "daily18_state_pkey": "PRIMARY KEY (feed)",
        "daily18_seen_pkey": "PRIMARY KEY (feed, klic)",
        "daily18_posts_pkey": "PRIMARY KEY (message_id)",
        "daily18_posts_feed_check": "CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime'))",
        "daily18_posts_source_kind_check": "CHECK (source_kind IN ('automatic', 'submission'))",
        "daily18_posts_submission_query_check": (
            "CHECK (source_kind <> 'submission' OR query IS NULL)"
        ),
        "daily18_posts_tags_array_check": "CHECK (jsonb_typeof(tags) = 'array')",
        "daily18_posts_rating_likes_check": "CHECK (rating_likes >= 0)",
        "daily18_posts_rating_dislikes_check": "CHECK (rating_dislikes >= 0)",
        "daily18_votes_pkey": "PRIMARY KEY (message_id, user_id)",
        "daily18_votes_vote_check": "CHECK (vote IN (-1, 1))",
        "daily18_votes_message_id_fkey": (
            "FOREIGN KEY (message_id) REFERENCES daily18_posts(message_id) ON DELETE CASCADE"
        ),
        "daily18_learning_state_pkey": "PRIMARY KEY (guild_id, feed)",
        "daily18_submissions_pkey": "PRIMARY KEY (id)",
        "daily18_submissions_status_check": (
            "CHECK (status IN ('pending', 'approved', 'rejected', 'used'))"
        ),
        "daily18_submissions_feed_check": "CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime'))",
        "daily18_submissions_tags_array_check": "CHECK (jsonb_typeof(tags) = 'array')",
    }
    for name, expected in expected_constraints.items():
        assert _catalog_definition(constraints[name]) == _catalog_definition(expected)

    for name in (
        "daily18_seen_cas",
        "daily18_posts_scope",
        "daily18_posts_posted_at",
        "daily18_posts_learning_scope",
        "daily18_votes_updated_at",
        "daily18_votes_learning_latest",
        "daily18_submissions_source_unique",
        "daily18_submissions_pending_queue",
        "daily18_submissions_submitter_rate",
    ):
        assert name in indexes


async def test_schema_converges_from_empty_partial_tables(clean_db):
    async with clean_db.acquire() as conn:
        await conn.execute("CREATE TABLE daily18_posts(message_id BIGINT PRIMARY KEY)")
        await conn.execute("CREATE TABLE daily18_votes(message_id BIGINT)")

    await _ensure(clean_db)
    await _ensure(clean_db)

    async with clean_db.acquire() as conn:
        post_columns = {
            row["column_name"]
            for row in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='daily18_posts'"
            )
        }
        vote_columns = {
            row["column_name"]
            for row in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema='public' AND table_name='daily18_votes'"
            )
        }
        constraints = {
            row["conname"]
            for row in await conn.fetch(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid IN ('daily18_posts'::regclass, 'daily18_votes'::regclass)"
            )
        }

    assert {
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
    } <= post_columns
    assert {"message_id", "user_id", "vote", "eligible_for_learning", "updated_at"} <= (
        vote_columns
    )
    assert {
        "daily18_posts_pkey",
        "daily18_votes_pkey",
        "daily18_votes_vote_check",
        "daily18_votes_message_id_fkey",
    } <= constraints


async def test_whole_schema_converges_from_empty_under_independent_pool_race(clean_db, pg_url):
    await _run_concurrent_schema_migrations(pg_url)
    await _ensure(clean_db)

    constraints, indexes = await _daily18_catalog(clean_db)

    _assert_canonical_daily18_catalog(constraints, indexes)
    assert constraints["daily18_votes_pkey"] == "primary key (message_id, user_id)"
    assert "on delete cascade" in constraints["daily18_votes_message_id_fkey"]
    assert constraints["daily18_learning_state_pkey"] == "primary key (guild_id, feed)"
    assert "queued" not in constraints["daily18_submissions_status_check"]
    assert (
        "unique index daily18_submissions_source_unique"
        in indexes["daily18_submissions_source_unique"]
    )
    assert indexes["daily18_votes_learning_latest"].endswith(
        "(message_id, eligible_for_learning, updated_at desc, user_id)"
    )


async def test_later_schema_objects_repair_malformed_same_names_by_definition(clean_db, pg_url):
    await _ensure(clean_db)
    async with clean_db.acquire() as conn:
        await conn.execute(
            "ALTER TABLE daily18_votes DROP CONSTRAINT daily18_votes_message_id_fkey"
        )
        await conn.execute("ALTER TABLE daily18_votes DROP CONSTRAINT daily18_votes_vote_check")
        await conn.execute(
            "ALTER TABLE daily18_votes ADD CONSTRAINT daily18_votes_vote_check "
            "CHECK (vote IN (-1, 0, 1))"
        )
        await conn.execute(
            "ALTER TABLE daily18_votes ADD CONSTRAINT daily18_votes_message_id_fkey "
            "FOREIGN KEY (message_id) REFERENCES daily18_posts(message_id)"
        )
        await conn.execute(
            "ALTER TABLE daily18_learning_state DROP CONSTRAINT daily18_learning_state_pkey"
        )
        await conn.execute(
            "ALTER TABLE daily18_learning_state ADD CONSTRAINT daily18_learning_state_pkey "
            "PRIMARY KEY (feed, guild_id)"
        )
        await conn.execute(
            "ALTER TABLE daily18_submissions DROP CONSTRAINT daily18_submissions_status_check"
        )
        await conn.execute(
            "ALTER TABLE daily18_submissions ADD CONSTRAINT daily18_submissions_status_check "
            "CHECK (status IN ('pending', 'approved', 'rejected', 'used', 'queued'))"
        )
        await conn.execute("DROP INDEX daily18_votes_learning_latest")
        await conn.execute("CREATE INDEX daily18_votes_learning_latest ON daily18_votes(user_id)")
        await conn.execute("DROP INDEX daily18_submissions_source_unique")
        await conn.execute(
            "CREATE UNIQUE INDEX daily18_submissions_source_unique "
            "ON daily18_submissions(source_id)"
        )

    await _run_concurrent_schema_migrations(pg_url)
    await _ensure(clean_db)
    constraints, indexes = await _daily18_catalog(clean_db)

    assert "0" not in constraints["daily18_votes_vote_check"]
    assert "on delete cascade" in constraints["daily18_votes_message_id_fkey"]
    assert constraints["daily18_learning_state_pkey"] == "primary key (guild_id, feed)"
    assert "queued" not in constraints["daily18_submissions_status_check"]
    assert indexes["daily18_votes_learning_latest"].endswith(
        "(message_id, eligible_for_learning, updated_at desc, user_id)"
    )
    assert indexes["daily18_submissions_source_unique"].endswith(
        "(guild_id, source_kind, source_id)"
    )


async def test_all_owned_schema_objects_repair_from_malformed_definitions_without_repeat_churn(
    clean_db, pg_url
):
    """Independent pools must repair every owned object once, then preserve its OID."""
    await _ensure(clean_db)
    async with clean_db.acquire() as conn:
        await conn.execute("ALTER TABLE daily18_state DROP CONSTRAINT daily18_state_pkey")
        await conn.execute(
            "ALTER TABLE daily18_state ADD CONSTRAINT daily18_state_pkey PRIMARY KEY (feed, poradi)"
        )
        await conn.execute("ALTER TABLE daily18_seen DROP CONSTRAINT daily18_seen_pkey")
        await conn.execute(
            "ALTER TABLE daily18_seen ADD CONSTRAINT daily18_seen_pkey PRIMARY KEY (klic, feed)"
        )
        await conn.execute("DROP INDEX daily18_seen_cas")
        await conn.execute("CREATE INDEX daily18_seen_cas ON daily18_seen(feed)")

        await conn.execute(
            "ALTER TABLE daily18_votes DROP CONSTRAINT daily18_votes_message_id_fkey"
        )
        await conn.execute("ALTER TABLE daily18_posts DROP CONSTRAINT daily18_posts_pkey")
        await conn.execute(
            "ALTER TABLE daily18_posts ADD CONSTRAINT daily18_posts_pkey "
            "PRIMARY KEY (guild_id, message_id)"
        )
        await conn.execute(
            "ALTER TABLE daily18_posts DROP CONSTRAINT daily18_posts_source_kind_check"
        )
        await conn.execute(
            "ALTER TABLE daily18_posts ADD CONSTRAINT daily18_posts_source_kind_check "
            "CHECK (source_kind IN ('automatic', 'legacy'))"
        )
        await conn.execute("DROP INDEX daily18_posts_scope")
        await conn.execute("CREATE INDEX daily18_posts_scope ON daily18_posts(message_id)")

        await conn.execute("ALTER TABLE daily18_votes DROP CONSTRAINT daily18_votes_pkey")
        await conn.execute(
            "ALTER TABLE daily18_votes ADD CONSTRAINT daily18_votes_pkey PRIMARY KEY (user_id, message_id)"
        )
        await conn.execute("ALTER TABLE daily18_votes DROP CONSTRAINT daily18_votes_vote_check")
        await conn.execute(
            "ALTER TABLE daily18_votes ADD CONSTRAINT daily18_votes_vote_check CHECK (vote IN (-1, 0, 1))"
        )
        await conn.execute("DROP INDEX daily18_votes_updated_at")
        await conn.execute("CREATE INDEX daily18_votes_updated_at ON daily18_votes(user_id)")

        await conn.execute(
            "ALTER TABLE daily18_learning_state DROP CONSTRAINT daily18_learning_state_pkey"
        )
        await conn.execute(
            "ALTER TABLE daily18_learning_state ADD CONSTRAINT daily18_learning_state_pkey "
            "PRIMARY KEY (feed, guild_id)"
        )
        await conn.execute(
            "ALTER TABLE daily18_submissions DROP CONSTRAINT daily18_submissions_pkey"
        )
        await conn.execute(
            "ALTER TABLE daily18_submissions ADD CONSTRAINT daily18_submissions_pkey "
            "PRIMARY KEY (guild_id, id)"
        )
        await conn.execute(
            "ALTER TABLE daily18_submissions DROP CONSTRAINT daily18_submissions_status_check"
        )
        await conn.execute(
            "ALTER TABLE daily18_submissions ADD CONSTRAINT daily18_submissions_status_check "
            "CHECK (status IN ('pending', 'approved', 'rejected', 'used', 'queued'))"
        )
        await conn.execute("DROP INDEX daily18_submissions_source_unique")
        await conn.execute(
            "CREATE UNIQUE INDEX daily18_submissions_source_unique ON daily18_submissions(source_id)"
        )

    await _run_concurrent_schema_migrations(pg_url)
    constraints, indexes = await _daily18_catalog(clean_db)
    _assert_canonical_daily18_catalog(constraints, indexes)
    first_oids = await _daily18_object_oids(clean_db)

    await _ensure(clean_db)
    second_oids = await _daily18_object_oids(clean_db)
    assert second_oids[0]["daily18_votes_vote_check"] == first_oids[0]["daily18_votes_vote_check"]
    assert second_oids == first_oids


async def test_post_ledger_and_database_constraints_are_real(clean_db):
    await _ensure(clean_db)
    await _post(clean_db, 101)

    async with clean_db.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT guild_id, channel_id, feed, source_kind, media_key, query, "
            "tags::text AS tags, rating_likes, rating_dislikes, posted_at "
            "FROM daily18_posts WHERE message_id=101"
        )
        assert row is not None
        assert dict(row) | {"tags": json.loads(row["tags"])} == {
            "guild_id": 10,
            "channel_id": 20,
            "feed": "holka",
            "source_kind": "automatic",
            "media_key": "redgifs:101",
            "query": "Solo Female",
            "tags": ["female", "solo"],
            "rating_likes": 0,
            "rating_dislikes": 0,
            "posted_at": row["posted_at"],
        }
        assert row["posted_at"] is not None

        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO daily18_votes(message_id,user_id,vote,eligible_for_learning) "
                "VALUES (101, 1, 0, FALSE)"
            )
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                "INSERT INTO daily18_votes(message_id,user_id,vote,eligible_for_learning) "
                "VALUES (999999, 1, 1, FALSE)"
            )


async def test_post_ledger_pg15_date_cases_cover_manual_conflict_rating_learning_submission_and_cleanup(
    clean_db,
):
    """Exercise both date CASE branches without leaving an aborted PG15 session."""
    await _ensure(clean_db)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)

    async with clean_db.acquire() as conn:
        assert await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="holka",
            den=date(2026, 8, 11),
            automaticky=True,
            poradi=1,
            media_key="redgifs:pg15-auto",
            fact_key=None,
            message_id=1501,
            guild_id=10,
            channel_id=20,
            source_kind="automatic",
            query="Solo Female",
            tags=("solo", "female"),
        )
        assert await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="holka",
            den=date(2026, 8, 12),
            automaticky=False,
            poradi=2,
            media_key="redgifs:pg15-manual",
            fact_key=None,
            message_id=1502,
            guild_id=10,
            channel_id=20,
            source_kind="automatic",
            query="Solo Female",
            tags=("solo", "female"),
        )
        assert await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="kluk",
            den=date(2026, 8, 12),
            automaticky=False,
            poradi=1,
            media_key="redgifs:pg15-manual-null",
            fact_key=None,
            message_id=1504,
            guild_id=10,
            channel_id=20,
            source_kind="automatic",
            query="Solo Male",
            tags=("solo", "male"),
        )

    async with clean_db.acquire() as conn:
        assert dict(
            await conn.fetchrow(
                "SELECT last_posted, poradi, last_message_id FROM daily18_state WHERE feed='holka'"
            )
        ) == {
            "last_posted": date(2026, 8, 11),
            "poradi": 2,
            "last_message_id": 1502,
        }
        assert (
            await conn.fetchval("SELECT last_posted FROM daily18_state WHERE feed='kluk'") is None
        )

    assert await Daily18Queries.prepni_hlas(
        clean_db,
        message_id=1501,
        guild_id=10,
        channel_id=20,
        user_id=1,
        vote=1,
        eligible=True,
        now=now,
    ) == VoteSummary(1, 0)
    profile = await _learning_profile(clean_db, 10, "holka", now)
    assert profile.eligible_vote_count == 1

    source = SubmissionSource(
        "holka", "redgifs", "Pg15Submission", "https://www.redgifs.com/watch/Pg15Submission"
    )
    created = await Daily18Queries.vytvor_navrh(
        clean_db,
        guild_id=10,
        submitter_id=99,
        source=source,
        tags=("solo", "female"),
        note=None,
        now=now,
    )
    assert created.status is SubmissionCreateStatus.CREATED
    assert created.submission_id is not None
    assert (
        await Daily18Queries.rozhodni_navrh(
            clean_db,
            guild_id=10,
            submission_id=created.submission_id,
            reviewer_id=7,
            approve=True,
            reason="ok",
        )
        is not None
    )
    async with clean_db.acquire() as conn:
        assert await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="holka",
            den=date(2026, 8, 12),
            automaticky=True,
            poradi=3,
            media_key=source.media_key,
            fact_key=None,
            message_id=1503,
            guild_id=10,
            channel_id=20,
            source_kind="submission",
            query=None,
            tags=("solo", "female"),
            submitter_id=99,
            submission_id=created.submission_id,
        )

    async with clean_db.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT status FROM daily18_submissions WHERE id=$1", created.submission_id
            )
            == "used"
        )
        with pytest.raises(RuntimeError, match="dedup konflikt"):
            await Daily18Queries.zapis_uspesny_post(
                conn,
                feed="holka",
                den=date(2026, 8, 13),
                automaticky=True,
                poradi=4,
                media_key="redgifs:pg15-auto",
                fact_key=None,
                message_id=1505,
                guild_id=10,
                channel_id=20,
                source_kind="automatic",
                query="Solo Female",
                tags=("solo", "female"),
            )
        assert dict(
            await conn.fetchrow(
                "SELECT last_posted, poradi, last_message_id FROM daily18_state WHERE feed='holka'"
            )
        ) == {
            "last_posted": date(2026, 8, 12),
            "poradi": 3,
            "last_message_id": 1503,
        }
        await conn.execute(
            "UPDATE daily18_submissions SET used_at=$2 WHERE id=$1",
            created.submission_id,
            now - timedelta(days=181),
        )
        assert await Daily18Queries.anonymizuj_navrhy(conn, now=now) == SubmissionRetentionResult(
            anonymized_used=1,
            unlinked_posts=1,
        )
        assert dict(
            await conn.fetchrow(
                "SELECT submitter_id, reviewer_id, note, review_reason "
                "FROM daily18_submissions WHERE id=$1",
                created.submission_id,
            )
        ) == {
            "submitter_id": None,
            "reviewer_id": None,
            "note": None,
            "review_reason": None,
        }
        assert (
            await conn.fetchval("SELECT submitter_id FROM daily18_posts WHERE message_id=1503")
            is None
        )
        assert await conn.fetchval("SELECT count(*) FROM daily18_posts") == 4
        assert (
            await conn.fetchval("SELECT rating_likes FROM daily18_posts WHERE message_id=1501") == 1
        )
        await conn.execute(
            "UPDATE daily18_posts SET posted_at=$2 WHERE message_id=$1",
            1501,
            now - timedelta(days=91),
        )

    assert await Daily18Queries.uklid_retenci(clean_db, now=now) == 1
    async with clean_db.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM daily18_votes WHERE message_id=1501") == 0
        assert (
            await conn.fetchval("SELECT rating_likes FROM daily18_posts WHERE message_id=1501") == 1
        )


async def test_two_identical_first_clicks_serialize_to_toggle_delete(clean_db):
    await _ensure(clean_db)
    await _post(clean_db, 201)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)

    results = await asyncio.gather(
        Daily18Queries.prepni_hlas(
            clean_db,
            message_id=201,
            guild_id=10,
            channel_id=20,
            user_id=77,
            vote=1,
            eligible=True,
            now=now,
        ),
        Daily18Queries.prepni_hlas(
            clean_db,
            message_id=201,
            guild_id=10,
            channel_id=20,
            user_id=77,
            vote=1,
            eligible=True,
            now=now,
        ),
    )

    assert set(results) == {VoteSummary(1, 0), VoteSummary(0, 0)}
    async with clean_db.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM daily18_votes WHERE message_id=201") == 0
        totals = await conn.fetchrow(
            "SELECT rating_likes, rating_dislikes FROM daily18_posts WHERE message_id=201"
        )
        assert dict(totals) == {"rating_likes": 0, "rating_dislikes": 0}


async def test_two_different_users_race_to_two_rows_and_matching_totals(clean_db):
    await _ensure(clean_db)
    await _post(clean_db, 202)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)

    await asyncio.gather(
        Daily18Queries.prepni_hlas(
            clean_db,
            message_id=202,
            guild_id=10,
            channel_id=20,
            user_id=1,
            vote=1,
            eligible=True,
            now=now,
        ),
        Daily18Queries.prepni_hlas(
            clean_db,
            message_id=202,
            guild_id=10,
            channel_id=20,
            user_id=2,
            vote=-1,
            eligible=False,
            now=now,
        ),
    )

    async with clean_db.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM daily18_votes WHERE message_id=202") == 2
        totals = await conn.fetchrow(
            "SELECT rating_likes, rating_dislikes FROM daily18_posts WHERE message_id=202"
        )
    assert dict(totals) == {"rating_likes": 1, "rating_dislikes": 1}


async def test_learning_aggregates_latest_distinct_eligible_votes_window_and_freeze_race(clean_db):
    """Learning must retain only the latest eligible vote for every voter/key."""
    await _ensure(clean_db)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    for message_id, tags in ((2101, ("solo", "female", "injected")), (2102, ("solo", "female"))):
        await _post(clean_db, message_id)
        async with clean_db.acquire() as conn:
            await conn.execute(
                "UPDATE daily18_posts SET posted_at=$2, tags=$3::jsonb WHERE message_id=$1",
                message_id,
                now,
                json.dumps(tags),
            )
    await _post(clean_db, 2103)
    async with clean_db.acquire() as conn:
        await conn.execute(
            "UPDATE daily18_posts SET posted_at=$2 WHERE message_id=$1",
            2103,
            now - timedelta(days=91),
        )
        for user_id in range(1, 6):
            await conn.execute(
                "INSERT INTO daily18_votes(message_id,user_id,vote,eligible_for_learning,updated_at) "
                "VALUES ($1,$2,$3,TRUE,$4)",
                2101,
                user_id,
                1,
                now - timedelta(minutes=2),
            )
        await conn.execute(
            "INSERT INTO daily18_votes(message_id,user_id,vote,eligible_for_learning,updated_at) "
            "VALUES (2102,1,-1,TRUE,$1)",
            now - timedelta(minutes=1),
        )
        await conn.execute(
            "INSERT INTO daily18_votes(message_id,user_id,vote,eligible_for_learning,updated_at) "
            "VALUES (2102,99,1,FALSE,$1)",
            now,
        )
        await conn.execute(
            "INSERT INTO daily18_votes(message_id,user_id,vote,eligible_for_learning,updated_at) "
            "VALUES (2103,100,1,TRUE,$1)",
            now,
        )

    profile = await _learning_profile(clean_db, 10, "holka", now)
    assert profile.is_active_for("holka") is True
    assert profile.eligible_vote_count == 6
    assert profile.rule_multiplier("Solo Female") == pytest.approx(1.0 + 0.60 * 3 / 13)
    assert profile.tag_bonus(("solo", "injected")) == pytest.approx(0.75 * 3 / 13)
    assert dict(profile.tag_affinities)["solo"] == pytest.approx(0.75 * 3 / 13)
    assert "injected" not in dict(profile.tag_affinities)

    await asyncio.gather(
        _freeze_learning(clean_db, guild_id=10, feed="holka", frozen=True, updated_by=1),
        _freeze_learning(clean_db, guild_id=10, feed="holka", frozen=False, updated_by=2),
    )
    async with clean_db.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM daily18_learning_state WHERE guild_id=10 AND feed='holka'"
            )
            == 1
        )
    await _freeze_learning(clean_db, guild_id=10, feed="holka", frozen=True, updated_by=3)
    assert (await _learning_profile(clean_db, 10, "holka", now)).frozen is True


async def test_learning_schema_rejects_invalid_post_source_and_keeps_submission_tag_feedback(
    clean_db,
):
    await _ensure(clean_db)
    await _ensure(clean_db)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    await _post(clean_db, 2201)
    async with clean_db.acquire() as conn:
        await conn.execute(
            "UPDATE daily18_posts SET posted_at=$2, tags=$3::jsonb WHERE message_id=$1",
            2201,
            now,
            json.dumps(["solo"]),
        )
        await conn.execute(
            """
            INSERT INTO daily18_posts(
              message_id,guild_id,channel_id,feed,source_kind,media_key,query,tags,posted_at
            ) VALUES ($1,10,20,'holka','submission','redgifs:submission',NULL,$2::jsonb,$3)
            """,
            2202,
            json.dumps(["female"]),
            now,
        )
        for user_id in range(1, 6):
            await conn.execute(
                "INSERT INTO daily18_votes(message_id,user_id,vote,eligible_for_learning,updated_at) "
                "VALUES ($1,$2,$3,TRUE,$4)",
                2201,
                user_id,
                1,
                now,
            )
            await conn.execute(
                "INSERT INTO daily18_votes(message_id,user_id,vote,eligible_for_learning,updated_at) "
                "VALUES ($1,$2,$3,TRUE,$4)",
                2202,
                user_id,
                -1,
                now,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("""
                INSERT INTO daily18_posts(
                  message_id,guild_id,channel_id,feed,source_kind,media_key,query,tags
                ) VALUES (2203,10,20,'holka','submission','redgifs:bad','Solo Female','[]'::jsonb)
                """)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("""
                INSERT INTO daily18_posts(
                  message_id,guild_id,channel_id,feed,source_kind,media_key,query,tags
                ) VALUES (2204,10,20,'holka','redgifs','redgifs:bad','Solo Female','[]'::jsonb)
                """)
        constraints = {row["conname"]: row["definition"] for row in await conn.fetch("""
                SELECT conname, pg_get_constraintdef(oid) AS definition
                FROM pg_constraint
                WHERE conrelid='daily18_posts'::regclass
                  AND conname IN ('daily18_posts_source_kind_check',
                                  'daily18_posts_submission_query_check')
                """)}

    profile = await _learning_profile(clean_db, 10, "holka", now)
    assert profile.rule_multiplier("Solo Female") == pytest.approx(1.0 + 0.60 * 5 / 13)
    assert dict(profile.tag_affinities)["female"] == pytest.approx(-0.75 * 5 / 13)
    assert set(constraints) == {
        "daily18_posts_source_kind_check",
        "daily18_posts_submission_query_check",
    }
    assert "automatic" in constraints["daily18_posts_source_kind_check"]
    assert "submission" in constraints["daily18_posts_source_kind_check"]
    assert "query IS NULL" in constraints["daily18_posts_submission_query_check"]


async def test_schema_provenance_repair_is_atomic_across_independent_pools(clean_db, pg_url):
    await _ensure(clean_db)
    async with clean_db.acquire() as conn:
        await conn.execute(
            "ALTER TABLE daily18_posts DROP CONSTRAINT daily18_posts_source_kind_check"
        )
        await conn.execute(
            "ALTER TABLE daily18_posts DROP CONSTRAINT daily18_posts_submission_query_check"
        )
        await conn.execute("DROP INDEX daily18_posts_learning_scope")
        await conn.execute("""
            INSERT INTO daily18_posts(
              message_id,guild_id,channel_id,feed,source_kind,media_key,query,tags,submission_id
            ) VALUES
              (2301,10,20,'holka','redgifs','redgifs:legacy-auto','Solo Female','[]'::jsonb,NULL),
              (2302,10,20,'holka','submission','redgifs:legacy-submission','Solo Female','[]'::jsonb,42)
            """)

    await _run_concurrent_schema_migrations(pg_url)

    await _ensure(clean_db)
    async with clean_db.acquire() as conn:
        repaired = {
            row["message_id"]: (row["source_kind"], row["query"])
            for row in await conn.fetch(
                "SELECT message_id, source_kind, query FROM daily18_posts WHERE message_id IN (2301,2302)"
            )
        }
        constraints = {row["conname"]: row["definition"] for row in await conn.fetch("""
                SELECT conname, pg_get_constraintdef(oid) AS definition
                FROM pg_constraint
                WHERE conrelid='daily18_posts'::regclass
                  AND conname IN ('daily18_posts_source_kind_check',
                                  'daily18_posts_submission_query_check')
                """)}
        learning_index = await conn.fetchrow("""
            SELECT indexrelid::regclass::text AS name, indisvalid
            FROM pg_index
            WHERE indexrelid = 'daily18_posts_learning_scope'::regclass
            """)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("""
                INSERT INTO daily18_posts(
                  message_id,guild_id,channel_id,feed,source_kind,media_key,query,tags
                ) VALUES (2303,10,20,'holka','redgifs','redgifs:invalid','Solo Female','[]'::jsonb)
                """)

    assert repaired == {
        2301: ("automatic", "Solo Female"),
        2302: ("submission", None),
    }
    assert set(constraints) == {
        "daily18_posts_source_kind_check",
        "daily18_posts_submission_query_check",
    }
    assert "automatic" in constraints["daily18_posts_source_kind_check"]
    assert "submission" in constraints["daily18_posts_source_kind_check"]
    assert "query IS NULL" in constraints["daily18_posts_submission_query_check"]
    assert learning_index is not None
    assert learning_index["name"] == "daily18_posts_learning_scope"
    assert learning_index["indisvalid"] is True


async def test_concurrent_schema_pool_cleanup_closes_first_when_second_create_fails():
    events: list[str] = []

    class Pool:
        async def close(self) -> None:
            events.append("first.close")

    calls = 0

    async def second_fails(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            events.append("first.create")
            return Pool()
        raise RuntimeError("second create failed")

    with pytest.raises(RuntimeError, match="second create failed"):
        await _run_concurrent_schema_migrations("postgresql://test", pool_factory=second_fails)

    assert events == ["first.create", "first.close"]


async def test_concurrent_schema_pool_cleanup_closes_first_after_second_close_failure():
    events: list[str] = []

    class Pool:
        def __init__(self, name: str, *, close_fails: bool = False):
            self.name = name
            self.close_fails = close_fails

        async def close(self) -> None:
            events.append(f"{self.name}.close")
            if self.close_fails:
                raise RuntimeError(f"{self.name} close failed")

    pools = iter((Pool("first"), Pool("second", close_fails=True)))

    async def factory(*_args, **_kwargs):
        return next(pools)

    async def noop(_pool) -> None:
        events.append("ensure")

    with pytest.raises(RuntimeError, match="second close failed"):
        await _run_concurrent_schema_migrations(
            "postgresql://test", pool_factory=factory, ensure_schema=noop
        )

    assert events == ["ensure"] * 6 + ["second.close", "first.close"]


async def test_concurrent_schema_pool_cleanup_preserves_second_create_primary():
    events: list[str] = []

    class CreateFailure(RuntimeError):
        pass

    class CleanupFailure(RuntimeError):
        pass

    class Pool:
        async def close(self) -> None:
            events.append("first.close")
            raise CleanupFailure("cleanup failed")

    calls = 0

    async def factory(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Pool()
        raise CreateFailure("second create failed")

    with pytest.raises(CreateFailure, match="second create failed") as caught:
        await _run_concurrent_schema_migrations("postgresql://test", pool_factory=factory)

    assert events == ["first.close"]
    assert tuple(type(error) for error in caught.value.daily18_cleanup_errors) == (CleanupFailure,)
    assert any("cleanup" in note.lower() for note in caught.value.__notes__)


async def test_concurrent_schema_pool_cleanup_preserves_migration_primary_and_both_cleanup_errors():
    events: list[str] = []

    class MigrationFailure(RuntimeError):
        pass

    class CleanupFailure(RuntimeError):
        pass

    class Pool:
        def __init__(self, name: str):
            self.name = name

        async def close(self) -> None:
            events.append(f"{self.name}.close")
            raise CleanupFailure(f"{self.name} cleanup failed")

    pools = iter((Pool("first"), Pool("second")))

    async def factory(*_args, **_kwargs):
        return next(pools)

    async def migration_fails(_pool) -> None:
        events.append("migration")
        raise MigrationFailure("migration failed")

    with pytest.raises(MigrationFailure, match="migration failed") as caught:
        await _run_concurrent_schema_migrations(
            "postgresql://test", pool_factory=factory, ensure_schema=migration_fails
        )

    assert events[-2:] == ["second.close", "first.close"]
    assert tuple(type(error) for error in caught.value.daily18_cleanup_errors) == (
        CleanupFailure,
        CleanupFailure,
    )


async def test_concurrent_schema_pool_cleanup_groups_cleanup_only_failures():
    class CleanupFailure(RuntimeError):
        pass

    class Pool:
        def __init__(self, name: str):
            self.name = name

        async def close(self) -> None:
            raise CleanupFailure(self.name)

    pools = iter((Pool("first"), Pool("second")))

    async def factory(*_args, **_kwargs):
        return next(pools)

    async def succeeds(_pool) -> None:
        return None

    with pytest.raises(ExceptionGroup) as caught:
        await _run_concurrent_schema_migrations(
            "postgresql://test", pool_factory=factory, ensure_schema=succeeds
        )

    assert tuple(type(error) for error in caught.value.exceptions) == (
        CleanupFailure,
        CleanupFailure,
    )


async def test_freeze_waits_for_lifecycle_profile_snapshot_and_releases_post_lock(clean_db):
    await _ensure(clean_db)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    async with Daily18Queries.post_lock(clean_db) as selection_conn:
        profile = await Daily18Queries.nacti_learning_profile(selection_conn, 10, "holka", now)
        freeze = asyncio.create_task(
            _freeze_under_post_lock(clean_db, guild_id=10, feed="holka", frozen=True, updated_by=77)
        )
        await asyncio.sleep(0.05)
        assert not freeze.done()
        assert profile.is_active_for("holka") is True
    await freeze
    assert (await _learning_profile(clean_db, 10, "holka", now)).frozen is True

    async with Daily18Queries.post_lock(clean_db):
        pass


async def test_cancelled_freeze_waiting_for_post_lock_releases_its_connection(clean_db):
    await _ensure(clean_db)
    async with Daily18Queries.post_lock(clean_db):
        freeze = asyncio.create_task(
            _freeze_under_post_lock(clean_db, guild_id=10, feed="holka", frozen=True, updated_by=77)
        )
        await asyncio.sleep(0.05)
        assert not freeze.done()
        freeze.cancel()
        with pytest.raises(asyncio.CancelledError):
            await freeze

    async with Daily18Queries.post_lock(clean_db):
        pass


async def test_scope_age_gate_and_retention_preserve_anonymous_totals(clean_db):
    await _ensure(clean_db)
    await _post(clean_db, 301)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)

    assert (
        await Daily18Queries.prepni_hlas(
            clean_db,
            message_id=301,
            guild_id=999,
            channel_id=20,
            user_id=1,
            vote=1,
            eligible=False,
            now=now,
        )
        is None
    )
    assert await Daily18Queries.prepni_hlas(
        clean_db,
        message_id=301,
        guild_id=10,
        channel_id=20,
        user_id=1,
        vote=1,
        eligible=True,
        now=now,
    ) == VoteSummary(1, 0)

    async with clean_db.acquire() as conn:
        await conn.execute(
            "UPDATE daily18_posts SET posted_at=$2 WHERE message_id=$1",
            301,
            now - timedelta(days=90),
        )

    assert (
        await Daily18Queries.prepni_hlas(
            clean_db,
            message_id=301,
            guild_id=10,
            channel_id=20,
            user_id=2,
            vote=-1,
            eligible=True,
            now=now,
        )
        is None
    )
    assert await Daily18Queries.uklid_retenci(clean_db, now=now) == 1

    async with clean_db.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM daily18_votes WHERE message_id=301") == 0
        totals = await conn.fetchrow(
            "SELECT rating_likes, rating_dislikes FROM daily18_posts WHERE message_id=301"
        )
    assert dict(totals) == {"rating_likes": 1, "rating_dislikes": 0}


async def test_submission_queue_is_unique_scoped_and_used_in_the_same_post_transaction(clean_db):
    await _ensure(clean_db)
    source = SubmissionSource(
        "holka", "redgifs", "Submission1", "https://www.redgifs.com/watch/Submission1"
    )
    created = await Daily18Queries.vytvor_navrh(
        clean_db,
        guild_id=10,
        submitter_id=99,
        source=source,
        tags=("solo", "female"),
        note="test",
        now=datetime(2026, 8, 11, 12, tzinfo=UTC),
    )
    assert created.status is SubmissionCreateStatus.CREATED
    assert created.submission_id is not None

    reviewed = await Daily18Queries.rozhodni_navrh(
        clean_db,
        guild_id=10,
        submission_id=created.submission_id,
        reviewer_id=7,
        approve=True,
        reason="ok",
    )
    assert reviewed is not None and reviewed.status is SubmissionStatus.APPROVED

    async with clean_db.acquire() as conn:
        await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="holka",
            den=date(2026, 8, 11),
            automaticky=True,
            poradi=1,
            media_key="redgifs:Submission1",
            fact_key=None,
            message_id=401,
            guild_id=10,
            channel_id=20,
            source_kind="submission",
            query=None,
            tags=("solo", "female"),
            submitter_id=99,
            submission_id=created.submission_id,
        )

    async with clean_db.acquire() as conn:
        used = await conn.fetchrow(
            "SELECT status, used_message_id FROM daily18_submissions WHERE id=$1",
            created.submission_id,
        )
        linked = await conn.fetchrow(
            "SELECT source_kind, query, submitter_id, submission_id FROM daily18_posts WHERE message_id=401"
        )
    assert dict(used) == {"status": "used", "used_message_id": 401}
    assert dict(linked) == {
        "source_kind": "submission",
        "query": None,
        "submitter_id": 99,
        "submission_id": created.submission_id,
    }

    duplicate = await Daily18Queries.vytvor_navrh(
        clean_db,
        guild_id=10,
        submitter_id=100,
        source=source,
        tags=(),
        note=None,
        now=datetime(2026, 8, 12, 12, tzinfo=UTC),
    )
    assert duplicate.status is SubmissionCreateStatus.DUPLICATE


async def test_submission_gather_races_enforce_same_source_pending_and_conditional_consumption(
    clean_db,
):
    await _ensure(clean_db)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    source = SubmissionSource(
        "holka", "redgifs", "RaceOne", "https://www.redgifs.com/watch/RaceOne"
    )

    same_source = await asyncio.gather(
        *(
            Daily18Queries.vytvor_navrh(
                clean_db, guild_id=10, submitter_id=99, source=source, tags=(), note=None, now=now
            )
            for _ in range(2)
        )
    )
    assert sorted(item.status for item in same_source) == [
        SubmissionCreateStatus.CREATED,
        SubmissionCreateStatus.DUPLICATE,
    ]
    submission_id = next(
        item.submission_id for item in same_source if item.submission_id is not None
    )

    decisions = await asyncio.gather(
        Daily18Queries.rozhodni_navrh(
            clean_db,
            guild_id=10,
            submission_id=submission_id,
            reviewer_id=1,
            approve=True,
            reason="ok",
        ),
        Daily18Queries.rozhodni_navrh(
            clean_db,
            guild_id=10,
            submission_id=submission_id,
            reviewer_id=2,
            approve=False,
            reason="no",
        ),
    )
    assert sum(item is not None for item in decisions) == 1
    winning_decision = next(item for item in decisions if item is not None)
    assert winning_decision.status in {SubmissionStatus.APPROVED, SubmissionStatus.REJECTED}
    async with clean_db.acquire() as conn:
        assert (
            await conn.fetchval("SELECT status FROM daily18_submissions WHERE id=$1", submission_id)
        ) == winning_decision.status.value

    consumer_source = SubmissionSource(
        "holka", "redgifs", "RaceConsumer", "https://www.redgifs.com/watch/RaceConsumer"
    )
    consumer_created = await Daily18Queries.vytvor_navrh(
        clean_db,
        guild_id=10,
        submitter_id=99,
        source=consumer_source,
        tags=(),
        note=None,
        now=now,
    )
    assert consumer_created.status is SubmissionCreateStatus.CREATED
    assert consumer_created.submission_id is not None
    assert (
        await Daily18Queries.rozhodni_navrh(
            clean_db,
            guild_id=10,
            submission_id=consumer_created.submission_id,
            reviewer_id=3,
            approve=True,
            reason="consumer-race",
        )
        is not None
    )

    async def consume(message_id: int):
        async with clean_db.acquire() as conn:
            return await Daily18Queries.zapis_uspesny_post(
                conn,
                feed="holka",
                den=date(2026, 8, 11),
                automaticky=True,
                poradi=message_id,
                media_key=consumer_source.media_key,
                fact_key=None,
                message_id=message_id,
                guild_id=10,
                channel_id=20,
                source_kind="submission",
                query=None,
                tags=(),
                submitter_id=99,
                submission_id=consumer_created.submission_id,
            )

    raced_consumers = await asyncio.gather(consume(501), consume(502), return_exceptions=True)
    assert sum(value is True for value in raced_consumers) == 1
    assert sum(isinstance(value, RuntimeError) for value in raced_consumers) == 1
    async with clean_db.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT count(*) FROM daily18_posts WHERE submission_id=$1",
                consumer_created.submission_id,
            )
            == 1
        )
        assert (
            await conn.fetchval(
                "SELECT status FROM daily18_submissions WHERE id=$1", consumer_created.submission_id
            )
            == "used"
        )


async def test_submission_create_rate_and_race_use_typed_timestamp_on_postgres(clean_db):
    """PG15 regression: create/rate/race all execute the rolling timestamp count."""
    await _ensure(clean_db)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)

    for number in range(5):
        created_for_rate = await Daily18Queries.vytvor_navrh(
            clean_db,
            guild_id=12,
            submitter_id=101,
            source=SubmissionSource(
                "holka", "redgifs", f"Rate{number}", f"https://www.redgifs.com/watch/Rate{number}"
            ),
            tags=(),
            note=None,
            now=now,
        )
        assert created_for_rate.status is SubmissionCreateStatus.CREATED
        assert created_for_rate.submission_id is not None
        assert (
            await Daily18Queries.rozhodni_navrh(
                clean_db,
                guild_id=12,
                submission_id=created_for_rate.submission_id,
                reviewer_id=1,
                approve=False,
                reason="test",
            )
            is not None
        )
    rate_limited = await Daily18Queries.vytvor_navrh(
        clean_db,
        guild_id=12,
        submitter_id=101,
        source=SubmissionSource("holka", "redgifs", "Rate6", "https://www.redgifs.com/watch/Rate6"),
        tags=(),
        note=None,
        now=now,
    )
    assert rate_limited.status is SubmissionCreateStatus.RATE_LIMIT

    pending_sources = [
        SubmissionSource(
            "holka",
            "redgifs",
            f"Pending{number}",
            f"https://www.redgifs.com/watch/Pending{number}",
        )
        for number in range(4)
    ]
    pending = await asyncio.gather(
        *(
            Daily18Queries.vytvor_navrh(
                clean_db,
                guild_id=11,
                submitter_id=100,
                source=source,
                tags=(),
                note=None,
                now=now,
            )
            for source in pending_sources
        )
    )
    assert sum(item.status is SubmissionCreateStatus.CREATED for item in pending) == 3
    assert sum(item.status is SubmissionCreateStatus.PENDING_LIMIT for item in pending) == 1

    source, created = next(
        (source, item)
        for source, item in zip(pending_sources, pending, strict=True)
        if item.status is SubmissionCreateStatus.CREATED
    )
    assert created.submission_id is not None
    approved = await Daily18Queries.rozhodni_navrh(
        clean_db,
        guild_id=11,
        submission_id=created.submission_id,
        reviewer_id=1,
        approve=True,
        reason="ok",
    )
    assert approved is not None
    async with clean_db.acquire() as conn:
        await conn.execute(
            "INSERT INTO daily18_seen(feed, klic) VALUES ($1, $2)", "holka", source.media_key
        )
        with pytest.raises(RuntimeError, match="dedup konflikt"):
            await Daily18Queries.zapis_uspesny_post(
                conn,
                feed="holka",
                den=date(2026, 8, 11),
                automaticky=True,
                poradi=1,
                media_key=source.media_key,
                fact_key=None,
                message_id=601,
                guild_id=11,
                channel_id=20,
                source_kind="submission",
                query=None,
                tags=(),
                submitter_id=100,
                submission_id=created.submission_id,
            )
        assert (
            await conn.fetchval(
                "SELECT status FROM daily18_submissions WHERE id=$1", created.submission_id
            )
            == "approved"
        )
        assert await conn.fetchval("SELECT count(*) FROM daily18_posts WHERE message_id=601") == 0
        assert await conn.fetchval("SELECT count(*) FROM daily18_state WHERE feed='holka'") == 0
        assert (
            await conn.fetchval("SELECT count(*) FROM daily18_seen WHERE klic=$1", source.media_key)
            == 1
        )


async def test_cleanup_waits_for_post_lock_before_expiring_old_approved_submission(clean_db):
    await _ensure(clean_db)
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    source = SubmissionSource(
        "holka", "redgifs", "OldApproved", "https://www.redgifs.com/watch/OldApproved"
    )
    created = await Daily18Queries.vytvor_navrh(
        clean_db,
        guild_id=13,
        submitter_id=102,
        source=source,
        tags=(),
        note=None,
        now=now - timedelta(days=100),
    )
    assert created.submission_id is not None
    assert (
        await Daily18Queries.rozhodni_navrh(
            clean_db,
            guild_id=13,
            submission_id=created.submission_id,
            reviewer_id=1,
            approve=True,
            reason="ok",
        )
        is not None
    )
    async with clean_db.acquire() as conn:
        await conn.execute(
            "UPDATE daily18_submissions SET reviewed_at=$2 WHERE id=$1",
            created.submission_id,
            now - timedelta(days=100),
        )
    async with clean_db.acquire() as cleanup_conn:
        async with Daily18Queries.post_lock(clean_db) as post_conn:
            cleanup = asyncio.create_task(Daily18Queries.anonymizuj_navrhy(cleanup_conn, now=now))
            await asyncio.sleep(0)
            assert not cleanup.done()
            assert await Daily18Queries.zapis_uspesny_post(
                post_conn,
                feed="holka",
                den=date(2026, 8, 11),
                automaticky=True,
                poradi=1,
                media_key="redgifs:OldApproved",
                fact_key=None,
                message_id=701,
                guild_id=13,
                channel_id=20,
                source_kind="submission",
                query=None,
                tags=(),
                submitter_id=102,
                submission_id=created.submission_id,
            )
        await cleanup
    async with clean_db.acquire() as conn:
        assert (
            await conn.fetchval(
                "SELECT status FROM daily18_submissions WHERE id=$1", created.submission_id
            )
            == "used"
        )
