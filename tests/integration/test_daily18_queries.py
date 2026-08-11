from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest

from bot.database.queries.daily18_queries import Daily18Queries
from bot.utils.daily18_rating import VoteSummary
from bot.utils.daily18_submissions import (
    SubmissionCreateStatus,
    SubmissionSource,
    SubmissionStatus,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _ensure(pool) -> None:
    await Daily18Queries.ensure_schema(pool)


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
            source_kind="redgifs",
            query="Solo Female",
            tags=("solo", "female", "solo"),
        )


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
            "source_kind": "redgifs",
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
            query="Solo Female",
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
            "SELECT source_kind, submitter_id, submission_id FROM daily18_posts WHERE message_id=401"
        )
    assert dict(used) == {"status": "used", "used_message_id": 401}
    assert dict(linked) == {
        "source_kind": "submission",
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
