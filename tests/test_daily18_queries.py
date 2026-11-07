from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime

import pytest

from bot.database.queries.daily18_queries import Daily18Queries, _catalog_definition
from bot.utils.daily18_rating import LEARNING_PROFILE_VERSION, Daily18Post, VoteSummary
from bot.utils.daily18_submissions import (
    QueueSource,
    SubmissionCreateStatus,
    SubmissionRetentionResult,
    SubmissionSource,
    SubmissionStatus,
)


class _Transaction:
    def __init__(self, conn: FakeConn):
        self.conn = conn

    async def __aenter__(self):
        self.conn.transaction_entered += 1
        return self

    async def __aexit__(self, exc_type, _exc, _tb):
        if exc_type is None:
            self.conn.transaction_committed += 1
            self.conn.schema_events.append("posts_transaction_commit")
        else:
            self.conn.transaction_rolled_back += 1
        return False


class _Acquire:
    def __init__(self, pool: FakePool):
        self.pool = pool

    async def __aenter__(self):
        self.pool.acquire_entered += 1
        return self.pool.conn

    async def __aexit__(self, _exc_type, _exc, _tb):
        self.pool.acquire_released += 1
        return False


class FakePool:
    def __init__(self, conn: FakeConn):
        self.conn = conn
        self.acquire_entered = 0
        self.acquire_released = 0

    def acquire(self):
        return _Acquire(self)


class FakeConn:
    def __init__(
        self,
        *,
        fetchval_result: int | None = None,
        fetch_rows: list[dict[str, str]] | None = None,
        conflicting_pairs: set[tuple[str, str]] | None = None,
        state_row: dict[str, object] | None = None,
        post_row: dict[str, object] | None = None,
        vote_row: dict[str, object] | None = None,
        submission_transition: dict[str, object] | None = None,
        retention_lock: bool = True,
        delete_count: int = 0,
        learning_query_rows: list[dict[str, object]] | None = None,
        learning_tag_rows: list[dict[str, object]] | None = None,
        learning_count: int = 0,
        learning_state: dict[str, object] | None = None,
    ):
        self.fetchval_result = fetchval_result
        self.fetch_rows = fetch_rows or []
        self.conflicting_pairs = conflicting_pairs or set()
        self.state_row = state_row
        self.post_row = post_row
        self.vote_row = vote_row
        self.submission_transition = submission_transition
        self.retention_lock = retention_lock
        self.delete_count = delete_count
        self.learning_query_rows = learning_query_rows or []
        self.learning_tag_rows = learning_tag_rows or []
        self.learning_count = learning_count
        self.learning_state = learning_state
        self.execute_calls: list[tuple[str, tuple[object, ...]]] = []
        self.fetch_calls: list[tuple[str, tuple[object, ...]]] = []
        self.fetchval_calls: list[tuple[str, tuple[object, ...]]] = []
        self.fetchrow_calls: list[tuple[str, tuple[object, ...]]] = []
        self.seen_pairs: set[tuple[str, str]] = set()
        self.transaction_entered = 0
        self.transaction_committed = 0
        self.transaction_rolled_back = 0
        self.schema_events: list[str] = []

    def transaction(self, *args, **kwargs):
        del args, kwargs
        return _Transaction(self)

    async def execute(self, sql: str, *args):
        self.execute_calls.append((sql, args))
        if "CREATE TABLE IF NOT EXISTS daily18_state" in sql:
            self.schema_events.append("create_state")
        elif "CREATE TABLE IF NOT EXISTS daily18_seen" in sql:
            self.schema_events.append("create_seen")
        elif "CREATE TABLE IF NOT EXISTS daily18_posts" in sql:
            self.schema_events.append("create_posts")
        elif "CREATE TABLE IF NOT EXISTS daily18_votes" in sql:
            self.schema_events.append("create_votes")
        elif "CREATE TABLE IF NOT EXISTS daily18_learning_state" in sql:
            self.schema_events.append("create_learning")
        elif "CREATE TABLE IF NOT EXISTS daily18_submissions" in sql:
            self.schema_events.append("create_submissions")
        elif "LOCK TABLE" in sql and "daily18_posts" in sql:
            self.schema_events.append("lock_posts")
        elif "CREATE INDEX daily18_posts_learning_scope" in sql:
            self.schema_events.append("learning_index")
        elif "UPDATE daily18_posts" in sql:
            self.schema_events.append("repair_posts")
        if "DELETE FROM daily18_votes" in sql:
            return f"DELETE {self.delete_count}"
        return "SELECT 1"

    async def fetch(self, sql: str, *args):
        self.fetch_calls.append((sql, args))
        if "latest_query_votes" in sql:
            return self.learning_query_rows
        if "latest_tag_votes" in sql:
            return self.learning_tag_rows
        return self.fetch_rows

    async def fetchval(self, sql: str, *args):
        self.fetchval_calls.append((sql, args))
        if "pg_advisory_xact_lock" in sql:
            self.schema_events.append("migration_lock")
        if "pg_try_advisory_xact_lock" in sql:
            return self.retention_lock
        if "COUNT(*)" in sql and "daily18_votes" in sql:
            return self.learning_count
        return self.fetchval_result

    async def fetchrow(self, sql: str, *args):
        self.fetchrow_calls.append((sql, args))
        if "FROM pg_constraint" in sql and "contype='p'" in sql:
            return None
        if "UPDATE daily18_submissions" in sql and "RETURNING feed" in sql:
            return (
                self.submission_transition
                if self.submission_transition is not None
                else {
                    "feed": "holka",
                    "source_kind": "redgifs",
                    "source_id": "AbC123",
                    "submitter_id": 20,
                }
            )
        if "SELECT last_posted, paused" in sql:
            return self.state_row
        if "FROM daily18_learning_state" in sql:
            return self.learning_state
        if "FROM daily18_posts" in sql and "FOR UPDATE" in sql:
            return self.post_row
        if "FROM daily18_posts" in sql:
            return self.post_row
        if "FROM daily18_votes" in sql:
            return self.vote_row
        if "UPDATE daily18_posts" in sql and "RETURNING rating_likes" in sql:
            assert self.post_row is not None
            return {
                "rating_likes": int(self.post_row["rating_likes"]) + int(args[1]),
                "rating_dislikes": int(self.post_row["rating_dislikes"]) + int(args[2]),
            }
        pair = (args[0], args[1])
        if pair in self.conflicting_pairs:
            return None
        self.seen_pairs.add(pair)
        return {"klic": args[1]}


class _AsyncpgRecordLike:
    """Indexable asyncpg-style row which intentionally is not a Mapping."""

    def __init__(self, **values: object):
        self._values = values

    def __getitem__(self, key: str) -> object:
        return self._values[key]

    def __iter__(self) -> Iterator[object]:
        return iter(self._values.values())

    def keys(self):
        return self._values.keys()


def test_catalog_definition_uznava_postgres_deparse_in_checku_bez_ddl_churnu():
    expected = "CHECK (feed IN ('holka', 'kluk', 'sranda', 'anime'))"
    postgres = (
        "CHECK ((feed = ANY (ARRAY['holka'::text, 'kluk'::text, "
        "'sranda'::text, 'anime'::text])))"
    )

    assert _catalog_definition(postgres) == _catalog_definition(expected)


def test_catalog_definition_uznava_postgres_deparse_slozeneho_checku_bez_ddl_churnu():
    expected = "CHECK (source_kind <> 'submission' OR query IS NULL)"
    postgres = "CHECK (((source_kind <> 'submission'::text) OR (query IS NULL)))"

    assert _catalog_definition(postgres) == _catalog_definition(expected)


def test_catalog_definition_uznava_postgres_btree_index_bez_ddl_churnu():
    expected = "CREATE INDEX daily18_seen_cas ON daily18_seen(seen_at)"
    postgres = "CREATE INDEX daily18_seen_cas ON daily18_seen USING btree (seen_at)"

    assert _catalog_definition(postgres) == _catalog_definition(expected)


def test_catalog_definition_uznava_postgres_zavorkovany_zaporny_numericky_literal():
    expected = "CHECK (vote IN (-1, 1))"
    postgres = "CHECK ((vote = ANY (ARRAY[(-1), 1])))"

    assert _catalog_definition(postgres) == _catalog_definition(expected)


def test_catalog_definition_uznava_postgres_integerovy_stringovy_literal_v_any_array():
    expected = "CHECK (vote IN (-1, 1))"
    postgres = "CHECK ((vote = ANY (ARRAY['-1'::integer, 1])))"

    assert _catalog_definition(postgres) == _catalog_definition(expected)


def test_catalog_definition_nemeni_textovy_numericky_literal_na_cislo():
    text = "CHECK (label IN ('-1', '1'))"
    postgres = "CHECK ((label = ANY (ARRAY['-1'::text, '1'::text])))"

    assert _catalog_definition(postgres) == _catalog_definition(text)
    assert _catalog_definition(postgres) != _catalog_definition("CHECK (label IN (-1, 1))")


@pytest.mark.parametrize(
    "postgres",
    (
        "CHECK ((other_vote = ANY (ARRAY[(-1), 1])))",
        "CHECK ((vote = ANY (ARRAY[(-2), 1])))",
        "CHECK ((vote <> ALL (ARRAY[(-1), 1])))",
    ),
)
def test_catalog_definition_zachova_rozliseni_sloupce_operatoru_a_hodnoty(postgres):
    expected = _catalog_definition("CHECK (vote IN (-1, 1))")

    assert _catalog_definition(postgres) != expected


def test_legacy_mutating_daily18_helpers_are_not_exposed():
    """Old independent order/seen writes would bypass the post-success transaction."""
    for name in ("zapis_odeslani", "dalsi_poradi", "videne", "zapamatuj"):
        assert not hasattr(Daily18Queries, name)


@pytest.mark.asyncio
async def test_schema_prida_id_discord_zpravy_idempotentnim_alterem():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    assert any(
        "ADD COLUMN IF NOT EXISTS last_message_id BIGINT" in sql
        for sql, _args in conn.execute_calls
    )


@pytest.mark.asyncio
async def test_schema_konverguje_post_ledger_votes_fk_constraints_a_indexy():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    sql = "\n".join(statement for statement, _args in conn.execute_calls)
    assert "CREATE TABLE IF NOT EXISTS daily18_posts" in sql
    assert "CREATE TABLE IF NOT EXISTS daily18_votes" in sql
    assert "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS guild_id" in sql
    assert "ALTER TABLE daily18_posts ADD COLUMN IF NOT EXISTS message_id" in sql
    assert "ALTER TABLE daily18_posts ALTER COLUMN guild_id SET NOT NULL" in sql
    assert "daily18_posts_pkey" in sql
    assert "ALTER TABLE daily18_votes ADD COLUMN IF NOT EXISTS eligible_for_learning" in sql
    assert "ALTER TABLE daily18_votes ADD COLUMN IF NOT EXISTS message_id" in sql
    assert "ALTER TABLE daily18_votes ALTER COLUMN vote SET NOT NULL" in sql
    assert "daily18_votes_pkey" in sql
    assert "REFERENCES daily18_posts(message_id) ON DELETE CASCADE" in sql
    assert "CHECK (vote IN (-1, 1))" in sql
    assert "rating_likes >= 0" in sql
    assert "daily18_posts_scope" in sql
    assert "daily18_posts_posted_at" in sql
    assert "daily18_votes_updated_at" in sql


@pytest.mark.asyncio
async def test_schema_prida_konvergentni_learning_state_a_agregacni_indexy():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    sql = "\n".join(statement for statement, _args in conn.execute_calls)
    assert "CREATE TABLE IF NOT EXISTS daily18_learning_state" in sql
    assert "PRIMARY KEY (guild_id, feed)" in sql
    assert "daily18_posts_learning_scope" in sql
    assert "daily18_votes_learning_latest" in sql


@pytest.mark.asyncio
async def test_schema_converguje_canonical_post_source_a_submission_query_constraint():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    sql = "\n".join(statement for statement, _args in conn.execute_calls)
    assert "UPDATE daily18_posts SET query = NULL WHERE source_kind = 'submission'" in sql
    assert "daily18_posts_source_kind_check" in sql
    assert "CHECK (source_kind IN ('automatic', 'submission'))" in sql
    assert "daily18_posts_submission_query_check" in sql
    assert "CHECK (source_kind <> 'submission' OR query IS NULL)" in sql


@pytest.mark.asyncio
async def test_schema_provenance_repair_uses_one_advisory_locked_transaction():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    assert conn.transaction_entered == 1
    assert conn.transaction_committed == 1
    assert any("pg_advisory_xact_lock" in sql for sql, _args in conn.fetchval_calls)


@pytest.mark.asyncio
async def test_cely_daily18_schema_je_v_jedne_advisory_transakci_a_poradi_locku():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    assert conn.transaction_entered == 1
    lock_index = conn.schema_events.index("migration_lock")
    commit_index = conn.schema_events.index("posts_transaction_commit")
    for event in (
        "create_state",
        "create_seen",
        "create_posts",
        "create_votes",
        "create_learning",
        "create_submissions",
        "lock_posts",
        "learning_index",
    ):
        assert lock_index < conn.schema_events.index(event) < commit_index


@pytest.mark.asyncio
async def test_schema_locks_daily18_posts_after_advisory_before_any_repair():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    assert conn.schema_events.index("migration_lock") < conn.schema_events.index("create_posts")
    assert conn.schema_events.index("create_posts") < conn.schema_events.index("lock_posts")
    assert conn.schema_events.index("lock_posts") < conn.schema_events.index("repair_posts")


@pytest.mark.asyncio
async def test_schema_creates_learning_index_inside_serialized_posts_transaction_once():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    assert conn.schema_events.count("learning_index") == 1
    assert conn.schema_events.index("lock_posts") < conn.schema_events.index("learning_index")
    assert conn.schema_events.index("learning_index") < conn.schema_events.index(
        "posts_transaction_commit"
    )


@pytest.mark.asyncio
async def test_learning_profile_uses_bound_window_latest_votes_and_allowlisted_tags():
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = FakeConn(
        learning_query_rows=[
            {"query": "Solo Female", "likes": 8, "dislikes": 0},
            {"query": "injected", "likes": 100, "dislikes": 0},
        ],
        learning_tag_rows=[
            {"tag": "solo", "likes": 5, "dislikes": 0, "voters": 5},
            {"tag": "injected", "likes": 100, "dislikes": 0, "voters": 20},
        ],
        learning_count=7,
        learning_state={"frozen": False},
    )

    profile = await Daily18Queries.nacti_learning_profile(conn, 10, "holka", now)

    assert profile.version == LEARNING_PROFILE_VERSION
    assert profile.eligible_vote_count == 7
    # signal = 8 / (8 + 8) = 0.5 → 1 + 1.2 * 0.5
    assert profile.rule_multiplier("Solo Female") == pytest.approx(1.60)
    assert profile.rule_multiplier("injected") == 1.0
    assert profile.tag_bonus(("solo", "injected")) == pytest.approx(5 / 13 * 0.75)
    sql = "\n".join(query for query, _args in conn.fetch_calls)
    assert "DISTINCT ON (vote.user_id, post.guild_id, post.feed, post.query)" in sql
    assert "DISTINCT ON (vote.user_id, post.guild_id, post.feed, tag.value)" in sql
    assert "post.posted_at >= $3::timestamptz - INTERVAL '90 days'" in sql
    assert all(args[2] == now for _query, args in conn.fetch_calls)
    assert conn.transaction_entered == 1


@pytest.mark.asyncio
async def test_learning_profile_converts_asyncpg_style_records_before_strict_validation():
    """Record rows must cross the query boundary as mappings, not fail closed."""
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    query_row = _AsyncpgRecordLike(query="Solo Female", likes=8, dislikes=0)
    tag_row = _AsyncpgRecordLike(tag="solo", likes=5, dislikes=0, voters=5)
    assert not isinstance(query_row, Mapping)
    assert not isinstance(tag_row, Mapping)
    conn = FakeConn(learning_count=7, learning_state={"frozen": False})
    conn.learning_query_rows = [query_row]
    conn.learning_tag_rows = [tag_row]

    profile = await Daily18Queries.nacti_learning_profile(conn, 10, "holka", now)

    assert profile.is_active_for("holka") is True
    assert profile.eligible_vote_count == 7
    # signal = 8 / (8 + 8) = 0.5 → 1 + 1.2 * 0.5
    assert profile.rule_multiplier("Solo Female") == pytest.approx(1.60)
    assert profile.tag_bonus(("solo",)) == pytest.approx(5 / 13 * 0.75)


@pytest.mark.asyncio
async def test_learning_profile_keeps_invalid_asyncpg_style_aggregates_failed_closed():
    """Converting a database record must not coerce invalid aggregate values."""
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = FakeConn(learning_count=7, learning_state={"frozen": False})
    conn.learning_query_rows = [_AsyncpgRecordLike(query="Solo Female", likes=True, dislikes=0)]
    conn.learning_tag_rows = [_AsyncpgRecordLike(tag="solo", likes=5, dislikes=0, voters=5)]

    profile = await Daily18Queries.nacti_learning_profile(conn, 10, "holka", now)

    assert profile.is_active_for("holka") is False
    assert profile.frozen is True
    assert profile.fallback_reason == "invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_count", [True, "1", 1.5, -1, None])
async def test_learning_profile_rejects_non_exact_eligible_vote_count_from_database(raw_count):
    """The database aggregate must reach LearningProfile's exact-int boundary unchanged."""
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = FakeConn(
        learning_query_rows=[{"query": "Solo Female", "likes": 8, "dislikes": 0}],
        learning_tag_rows=[{"tag": "solo", "likes": 5, "dislikes": 0, "voters": 5}],
        learning_count=raw_count,
        learning_state={"frozen": False},
    )

    profile = await Daily18Queries.nacti_learning_profile(conn, 10, "holka", now)

    assert profile.is_active_for("holka") is False
    assert profile.frozen is True
    assert profile.fallback_reason == "invalid"


@pytest.mark.asyncio
async def test_anime_learning_profile_counts_allowlisted_booru_tags_without_queries():
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = FakeConn(
        learning_query_rows=[{"query": "Solo Female", "likes": 8, "dislikes": 0}],
        learning_tag_rows=[
            {"tag": "cat_ears", "likes": 3, "dislikes": 0, "voters": 3},
            {"tag": "school_uniform", "likes": 100, "dislikes": 0, "voters": 20},
        ],
        learning_count=3,
        learning_state={"frozen": False},
    )

    profile = await Daily18Queries.nacti_learning_profile(conn, 10, "anime", now)

    assert profile.is_active_for("anime") is True
    assert profile.query_multipliers == ()
    assert dict(profile.tag_affinities) == {"cat_ears": pytest.approx(3 / 11 * 0.75)}
    tag_args = [args for query, args in conn.fetch_calls if "latest_tag_votes" in query]
    assert tag_args and tag_args[0][1] == "anime"
    assert "cat_ears" in tag_args[0][3] and "school_uniform" not in tag_args[0][3]


@pytest.mark.asyncio
@pytest.mark.parametrize("feed", ["kluk", "sranda"])
async def test_removed_rooms_have_no_learning_profile(feed):
    conn = FakeConn(learning_state={"frozen": False})

    profile = await Daily18Queries.nacti_learning_profile(
        conn, 10, feed, datetime(2026, 8, 11, 12, tzinfo=UTC)
    )

    assert profile.is_active_for(feed) is False
    assert conn.fetch_calls == []
    with pytest.raises(ValueError):
        await Daily18Queries.nastav_learning_frozen(
            conn, guild_id=10, feed=feed, frozen=True, updated_by=20
        )


@pytest.mark.asyncio
async def test_learning_freeze_is_atomic_upsert_and_persists_actor():
    conn = FakeConn()

    await Daily18Queries.nastav_learning_frozen(
        conn, guild_id=10, feed="holka", frozen=True, updated_by=20
    )

    sql, args = conn.execute_calls[-1]
    assert "INSERT INTO daily18_learning_state" in sql
    assert "ON CONFLICT (guild_id, feed) DO UPDATE" in sql
    assert args == (10, "holka", True, 20)


@pytest.mark.asyncio
async def test_learning_query_uses_lifecycle_connection_and_excludes_submissions_but_keeps_tags():
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = FakeConn(
        learning_query_rows=[{"query": "Solo Female", "likes": 8, "dislikes": 0}],
        learning_tag_rows=[{"tag": "solo", "likes": 8, "dislikes": 0, "voters": 5}],
        learning_count=8,
        learning_state={"frozen": True},
    )

    profile = await Daily18Queries.nacti_learning_profile(conn, 10, "holka", now)

    assert profile.frozen is True
    assert profile.eligible_vote_count == 8
    assert profile.tag_affinities
    sql = "\n".join(query for query, _args in conn.fetch_calls)
    assert "post.source_kind = 'automatic'" in sql
    assert "latest_tag_votes" in sql


@pytest.mark.asyncio
async def test_submission_post_cannot_persist_a_learning_query():
    conn = FakeConn()

    with pytest.raises(ValueError, match="nesmí mít learning query"):
        await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="holka",
            den=date(2026, 8, 11),
            automaticky=False,
            poradi=1,
            media_key="redgifs:submission",
            fact_key=None,
            message_id=1,
            guild_id=10,
            channel_id=20,
            source_kind="submission",
            query="Solo Female",
            tags=("solo",),
            submitter_id=2,
            submission_id=3,
        )
    assert conn.execute_calls == []


@pytest.mark.asyncio
async def test_schema_constraint_repair_nezameni_shodne_jmeno_z_jine_tabulky():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    constraint_lookups = {
        args
        for statement, args in conn.fetchval_calls
        if "pg_get_constraintdef" in statement and len(args) == 2
    }
    for table, constraint in (
        ("daily18_posts", "daily18_posts_feed_check"),
        ("daily18_posts", "daily18_posts_tags_array_check"),
        ("daily18_votes", "daily18_votes_vote_check"),
        ("daily18_votes", "daily18_votes_message_id_fkey"),
    ):
        assert (table, constraint) in constraint_lookups


@pytest.mark.asyncio
async def test_videne_globalne_cte_klice_napric_feedem_podle_prefixu():
    conn = FakeConn(fetch_rows=[{"klic": "redgifs:Abc"}, {"klic": "redgifs:Def"}])

    assert await Daily18Queries.videne_globalne(conn, "redgifs:%") == {
        "redgifs:Abc",
        "redgifs:Def",
    }
    assert conn.fetch_calls == [
        ("SELECT klic FROM daily18_seen WHERE klic LIKE $1", ("redgifs:%",))
    ]
    assert conn.execute_calls == []


@pytest.mark.asyncio
async def test_videne_pro_feed_cte_booru_klice_jen_z_jednoho_feedu():
    conn = FakeConn(fetch_rows=[{"klic": "danbooru:1"}, {"klic": "yandere:2"}])

    assert await Daily18Queries.videne_pro_feed(conn, "anime") == {
        "danbooru:1",
        "yandere:2",
    }
    assert conn.fetch_calls == [("SELECT klic FROM daily18_seen WHERE feed=$1", ("anime",))]


@pytest.mark.asyncio
async def test_nahled_poradi_jen_cte_a_pricte_jedna():
    conn = FakeConn(fetchval_result=8)

    assert await Daily18Queries.nahled_poradi(conn, "holka") == 9
    assert conn.fetchval_calls[0][1] == ("holka",)
    assert "SELECT poradi" in conn.fetchval_calls[0][0]
    assert conn.execute_calls == []


@pytest.mark.asyncio
async def test_stav_na_conn_znovu_cte_splatnost_na_zamcenem_spojeni():
    conn = FakeConn(state_row={"last_posted": date(2026, 8, 10), "paused": False})

    assert await Daily18Queries.stav_na_conn(conn, "holka") == (
        date(2026, 8, 10),
        False,
    )
    assert conn.fetchrow_calls == [
        (
            "SELECT last_posted, paused FROM daily18_state WHERE feed=$1",
            ("holka",),
        )
    ]


@pytest.mark.asyncio
async def test_post_lock_drzi_jedno_spojeni_a_vzdy_jej_odemkne():
    conn = FakeConn()
    pool = FakePool(conn)

    async with Daily18Queries.post_lock(pool) as locked_conn:
        assert locked_conn is conn
        assert "pg_advisory_lock" in conn.execute_calls[0][0]
        assert "pg_advisory_unlock" not in conn.execute_calls[0][0]

    assert pool.acquire_entered == 1
    assert pool.acquire_released == 1
    assert "pg_advisory_unlock" in conn.execute_calls[-1][0]
    assert conn.execute_calls[0][1] == conn.execute_calls[-1][1]


@pytest.mark.asyncio
async def test_post_lock_odemkne_i_po_vyjimce():
    conn = FakeConn()
    pool = FakePool(conn)

    with pytest.raises(RuntimeError, match="odeslani selhalo"):
        async with Daily18Queries.post_lock(pool):
            raise RuntimeError("odeslani selhalo")

    assert "pg_advisory_unlock" in conn.execute_calls[-1][0]
    assert pool.acquire_released == 1


@pytest.mark.asyncio
async def test_post_lock_bez_poolu_je_explicitni_chyba():
    with pytest.raises(RuntimeError, match="databaz"):
        async with Daily18Queries.post_lock(None):
            pytest.fail("bez poolu se nesmi vstoupit do zamku")


@pytest.mark.asyncio
async def test_submission_cleanup_lock_je_samostatny_a_druha_instance_preskoci_praci():
    conn = FakeConn(fetchval_result=True)
    async with Daily18Queries.submission_cleanup_lock(FakePool(conn)) as locked:
        assert locked is conn
    assert "pg_try_advisory_lock" in conn.fetchval_calls[0][0]
    assert "pg_advisory_unlock" in conn.execute_calls[-1][0]

    skipped = FakeConn(fetchval_result=False)
    async with Daily18Queries.submission_cleanup_lock(FakePool(skipped)) as locked:
        assert locked is None
    assert not skipped.execute_calls


@pytest.mark.asyncio
async def test_uspesny_post_zapise_stav_a_oba_dedup_klice_v_transakci():
    conn = FakeConn()

    ok = await Daily18Queries.zapis_uspesny_post(
        conn,
        feed="holka",
        den=date(2026, 8, 11),
        automaticky=True,
        poradi=9,
        media_key="redgifs:Abc123",
        fact_key="wikimedia:deadbeef",
        message_id=1536747365422071849,
        guild_id=840,
        channel_id=841,
        source_kind="redgifs",
        query="Solo Female",
        tags=("solo", "female"),
    )

    assert ok is True
    assert conn.transaction_entered == 1
    assert conn.transaction_committed == 1
    assert conn.transaction_rolled_back == 0
    state_sql, state_args = conn.execute_calls[0]
    assert "daily18_state" in state_sql
    assert "last_message_id" in state_sql
    assert "VALUES ($1, CASE WHEN $3 THEN $2::date ELSE NULL END, $4, $5)" in state_sql
    assert "last_posted = CASE WHEN $3\n                    THEN $2::date" in state_sql
    assert state_args == (
        "holka",
        date(2026, 8, 11),
        True,
        9,
        1536747365422071849,
    )
    assert ("holka", "redgifs:Abc123") in conn.seen_pairs
    assert ("__facts__", "wikimedia:deadbeef") in conn.seen_pairs
    ledger_sql, ledger_args = next(
        (sql, args) for sql, args in conn.execute_calls if "INSERT INTO daily18_posts" in sql
    )
    assert "rating_likes" not in ledger_sql
    assert ledger_args == (
        1536747365422071849,
        840,
        841,
        "holka",
        "redgifs",
        "redgifs:Abc123",
        "Solo Female",
        json.dumps(["female", "solo"], ensure_ascii=False),
        None,
        None,
    )


@pytest.mark.asyncio
async def test_rucni_post_neprepise_last_posted():
    conn = FakeConn()

    await Daily18Queries.zapis_uspesny_post(
        conn,
        feed="kluk",
        den=date(2026, 8, 11),
        automaticky=False,
        poradi=4,
        media_key="redgifs:X",
        fact_key=None,
        message_id=123,
        guild_id=840,
        channel_id=841,
        source_kind="redgifs",
        query="Twink",
        tags=("twink",),
    )

    state_sql, state_args = conn.execute_calls[0]
    assert "VALUES ($1, CASE WHEN $3 THEN $2::date ELSE NULL END, $4, $5)" in state_sql
    assert "last_posted = CASE WHEN $3\n                    THEN $2::date" in state_sql
    assert state_args[2] is False
    assert conn.seen_pairs == {("kluk", "redgifs:X")}


@pytest.mark.asyncio
async def test_konflikt_dedup_klice_vyhodi_a_transakce_se_vrati():
    conn = FakeConn(conflicting_pairs={("holka", "redgifs:duplicitni")})

    with pytest.raises(RuntimeError, match="redgifs:duplicitni"):
        await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="holka",
            den=date(2026, 8, 11),
            automaticky=True,
            poradi=9,
            media_key="redgifs:duplicitni",
            fact_key=None,
            message_id=456,
            guild_id=840,
            channel_id=841,
            source_kind="redgifs",
            query="Solo Female",
            tags=("solo", "female"),
        )

    assert conn.transaction_entered == 1
    assert conn.transaction_committed == 0
    assert conn.transaction_rolled_back == 1


@pytest.mark.asyncio
async def test_konflikt_fact_klice_take_vrati_celou_transakci():
    conn = FakeConn(conflicting_pairs={("__facts__", "wikimedia:duplicitni")})

    with pytest.raises(RuntimeError, match="wikimedia:duplicitni"):
        await Daily18Queries.zapis_uspesny_post(
            conn,
            feed="anime",
            den=date(2026, 8, 11),
            automaticky=True,
            poradi=5,
            media_key="reddit:novy",
            fact_key="wikimedia:duplicitni",
            message_id=789,
            guild_id=840,
            channel_id=841,
            source_kind="anime",
            query=None,
            tags=("catgirl",),
        )

    assert conn.transaction_rolled_back == 1


def _post_row(*, posted_at: datetime | None = None, guild_id: int = 10, channel_id: int = 20):
    return {
        "message_id": 30,
        "guild_id": guild_id,
        "channel_id": channel_id,
        "posted_at": posted_at or datetime(2026, 8, 11, 10, tzinfo=UTC),
        "rating_likes": 0,
        "rating_dislikes": 0,
    }


@pytest.mark.asyncio
async def test_nacti_post_vrati_autoritativni_scope_cas_a_totals():
    posted_at = datetime(2026, 8, 11, 10, tzinfo=UTC)
    conn = FakeConn(
        post_row={
            **_post_row(posted_at=posted_at),
            "rating_likes": 4,
            "rating_dislikes": 2,
        }
    )

    assert await Daily18Queries.nacti_post(FakePool(conn), 30) == Daily18Post(
        message_id=30,
        guild_id=10,
        channel_id=20,
        posted_at=posted_at,
        summary=VoteSummary(4, 2),
    )
    assert "FOR UPDATE" not in conn.fetchrow_calls[0][0]


@pytest.mark.asyncio
async def test_prvni_hlas_zamkne_parent_pred_vote_a_atomicky_pricte_total():
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = FakeConn(post_row=_post_row())

    result = await Daily18Queries.prepni_hlas(
        FakePool(conn),
        message_id=30,
        guild_id=10,
        channel_id=20,
        user_id=40,
        vote=1,
        eligible=True,
        now=now,
    )

    assert result == VoteSummary(1, 0)
    assert conn.transaction_committed == 1
    assert "FOR UPDATE" in conn.fetchrow_calls[0][0]
    assert "daily18_votes" in conn.fetchrow_calls[1][0]
    _insert_sql, insert_args = next(
        (sql, args) for sql, args in conn.execute_calls if "INSERT INTO daily18_votes" in sql
    )
    assert insert_args == (30, 40, 1, True, now)
    assert "rating_likes = rating_likes + $2" in conn.fetchrow_calls[-1][0]
    assert conn.fetchrow_calls[-1][1] == (30, 1, 0)


@pytest.mark.asyncio
async def test_stejny_hlas_se_odstrani_a_opacny_se_prepne():
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    same = FakeConn(
        post_row={**_post_row(), "rating_likes": 1},
        vote_row={"vote": 1},
    )
    switched = FakeConn(
        post_row={**_post_row(), "rating_dislikes": 1},
        vote_row={"vote": -1},
    )

    assert await Daily18Queries.prepni_hlas(
        FakePool(same),
        message_id=30,
        guild_id=10,
        channel_id=20,
        user_id=40,
        vote=1,
        eligible=False,
        now=now,
    ) == VoteSummary(0, 0)
    assert any("DELETE FROM daily18_votes" in sql for sql, _args in same.execute_calls)

    assert await Daily18Queries.prepni_hlas(
        FakePool(switched),
        message_id=30,
        guild_id=10,
        channel_id=20,
        user_id=40,
        vote=1,
        eligible=True,
        now=now,
    ) == VoteSummary(1, 0)
    _update_sql, update_args = next(
        (sql, args) for sql, args in switched.execute_calls if "UPDATE daily18_votes" in sql
    )
    assert update_args == (30, 40, 1, True, now)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "post_row",
    [
        None,
        _post_row(guild_id=999),
        _post_row(channel_id=999),
        _post_row(posted_at=datetime(2026, 5, 13, 12, tzinfo=UTC)),
    ],
)
async def test_neznamy_cizi_nebo_stary_post_nevytvori_hlas(post_row):
    conn = FakeConn(post_row=post_row)

    result = await Daily18Queries.prepni_hlas(
        FakePool(conn),
        message_id=30,
        guild_id=10,
        channel_id=20,
        user_id=40,
        vote=-1,
        eligible=False,
        now=datetime(2026, 8, 11, 12, tzinfo=UTC),
    )

    assert result is None
    assert not any("daily18_votes" in sql for sql, _args in conn.execute_calls)


@pytest.mark.asyncio
async def test_retence_ma_vlastni_lock_a_maze_jen_identity_ne_totals():
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = FakeConn(delete_count=3)

    assert await Daily18Queries.uklid_retenci(FakePool(conn), now=now) == 3

    assert "pg_try_advisory_xact_lock" in conn.fetchval_calls[0][0]
    delete_sql, delete_args = next(
        (sql, args) for sql, args in conn.execute_calls if "DELETE FROM daily18_votes" in sql
    )
    assert "USING daily18_posts" in delete_sql
    assert "posted_at" in delete_sql
    assert "UPDATE daily18_posts" not in delete_sql
    assert delete_args == (now,)


@pytest.mark.asyncio
async def test_retence_bez_ziskaneho_locku_nedela_praci():
    conn = FakeConn(retention_lock=False)

    assert (
        await Daily18Queries.uklid_retenci(FakePool(conn), now=datetime(2026, 8, 11, tzinfo=UTC))
        == 0
    )
    assert not any("DELETE FROM daily18_votes" in sql for sql, _args in conn.execute_calls)


@pytest.mark.asyncio
async def test_datetime_aritmetika_typuje_vsechny_postgres_parametry():
    """Every parameter participating in timestamp arithmetic must be explicit."""
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    submission_conn = _SubmissionConn()
    await Daily18Queries.vytvor_navrh(
        FakePool(submission_conn),
        guild_id=10,
        submitter_id=20,
        source=SubmissionSource(
            "holka", "redgifs", "TypedClock", "https://www.redgifs.com/watch/TypedClock"
        ),
        tags=(),
        note=None,
        now=now,
    )
    cleanup_conn = _SubmissionConn(update_counts=[0, 0, 0, 0, 0])
    assert (
        await Daily18Queries.anonymizuj_navrhy(cleanup_conn, now=now) == SubmissionRetentionResult()
    )
    retention_conn = FakeConn(fetchval_result=True)
    assert await Daily18Queries.uklid_retenci(FakePool(retention_conn), now=now) == 0
    learning_conn = FakeConn(fetchval_result=0, learning_state={"frozen": False})
    assert (
        await Daily18Queries.nacti_learning_profile(learning_conn, 10, "holka", now)
    ).frozen is False

    recent_sql = next(
        sql for sql, _args in submission_conn.fetchval_calls if "created_at >=" in sql
    )
    cleanup_sql = [sql for sql, _args in cleanup_conn.execute_calls if "INTERVAL" in sql]
    retention_sql = next(
        sql for sql, _args in retention_conn.execute_calls if "posted_at <=" in sql
    )
    learning_sql = [
        sql
        for sql, _args in [*learning_conn.fetchval_calls, *learning_conn.fetch_calls]
        if "posted_at >=" in sql
    ]

    assert "$3::timestamptz - INTERVAL '24 hours'" in recent_sql
    assert len(cleanup_sql) == 5
    assert all("$1::timestamptz - INTERVAL" in sql for sql in cleanup_sql)
    assert "$1::timestamptz - INTERVAL '90 days'" in retention_sql
    assert len(learning_sql) == 3
    assert all("$3::timestamptz - INTERVAL '90 days'" in sql for sql in learning_sql)


class _DuplicateSubmissionError(Exception):
    sqlstate = "23505"


def _submission_row(**overrides):
    row = {
        "id": 91,
        "guild_id": 10,
        "submitter_id": 20,
        "feed": "holka",
        "source_kind": "redgifs",
        "source_id": "AbC123",
        "canonical_url": "https://www.redgifs.com/watch/AbC123",
        "tags": ["female", "solo"],
        "note": "poznamka",
        "status": "pending",
        "reviewer_id": None,
        "review_reason": None,
        "created_at": datetime(2026, 8, 11, 10, tzinfo=UTC),
        "reviewed_at": None,
        "used_at": None,
        "used_message_id": None,
    }
    row.update(overrides)
    return row


class _SubmissionConn(FakeConn):
    def __init__(
        self,
        *,
        pending_count=0,
        daily_count=0,
        submission_rows=None,
        duplicate=False,
        update_counts=None,
    ):
        super().__init__()
        self.pending_count = pending_count
        self.daily_count = daily_count
        self.submission_rows = submission_rows or []
        self.duplicate = duplicate
        self.update_counts = list(update_counts or [])

    async def fetchval(self, sql: str, *args):
        self.fetchval_calls.append((sql, args))
        if "pg_try_advisory" in sql:
            return True
        if "status = 'pending'" in sql and "COUNT" in sql:
            return self.pending_count
        if "created_at" in sql and "COUNT" in sql:
            return self.daily_count
        return self.fetchval_result

    async def fetchrow(self, sql: str, *args):
        self.fetchrow_calls.append((sql, args))
        if "INSERT INTO daily18_submissions" in sql:
            if self.duplicate:
                raise _DuplicateSubmissionError("duplicate")
            return {"id": 91}
        if "daily18_submissions" in sql:
            return self.submission_rows[0] if self.submission_rows else None
        return await super().fetchrow(sql, *args)

    async def fetch(self, sql: str, *args):
        self.fetch_calls.append((sql, args))
        return self.submission_rows

    async def execute(self, sql: str, *args):
        self.execute_calls.append((sql, args))
        if self.update_counts and "UPDATE" in sql:
            return f"UPDATE {self.update_counts.pop(0)}"
        return "UPDATE 1"


@pytest.mark.asyncio
async def test_schema_konverguje_submission_frontu_se_stalym_dedupem():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    sql = "\n".join(statement for statement, _args in conn.execute_calls)
    assert "CREATE TABLE IF NOT EXISTS daily18_submissions" in sql
    assert "daily18_submissions_status_check" in sql
    assert "CHECK (status IN ('pending', 'approved', 'rejected', 'used'))" in sql
    assert "ALTER TABLE daily18_submissions ADD COLUMN IF NOT EXISTS reviewer_id" in sql
    assert "daily18_submissions_source_unique" in sql
    assert "ON daily18_submissions(guild_id, source_kind, source_id)" in sql
    assert "daily18_submissions_pending_queue" in sql


@pytest.mark.asyncio
async def test_vytvor_navrh_zamkne_user_i_source_a_vynuti_oba_limity():
    source = SubmissionSource("holka", "redgifs", "AbC123", "https://www.redgifs.com/watch/AbC123")
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = _SubmissionConn()

    result = await Daily18Queries.vytvor_navrh(
        FakePool(conn),
        guild_id=10,
        submitter_id=20,
        source=source,
        tags=("solo", "female"),
        note="poznamka",
        now=now,
    )

    assert result.status is SubmissionCreateStatus.CREATED
    assert result.submission_id == 91
    assert conn.transaction_committed == 1
    advisory = [call for call in conn.fetchval_calls if "pg_advisory_xact_lock" in call[0]]
    assert len(advisory) == 2
    assert advisory[0][1][0] < advisory[1][1][0]
    insert_sql, insert_args = next(
        call for call in conn.fetchrow_calls if "INSERT INTO daily18_submissions" in call[0]
    )
    assert "status" in insert_sql
    assert insert_args[:6] == (10, 20, "holka", "redgifs", "AbC123", source.canonical_url)
    assert insert_args[-1] == now

    pending = await Daily18Queries.vytvor_navrh(
        FakePool(_SubmissionConn(pending_count=3)),
        guild_id=10,
        submitter_id=20,
        source=source,
        tags=(),
        note=None,
        now=now,
    )
    rate = await Daily18Queries.vytvor_navrh(
        FakePool(_SubmissionConn(daily_count=5)),
        guild_id=10,
        submitter_id=20,
        source=source,
        tags=(),
        note=None,
        now=now,
    )
    duplicate = await Daily18Queries.vytvor_navrh(
        FakePool(_SubmissionConn(duplicate=True)),
        guild_id=10,
        submitter_id=20,
        source=source,
        tags=(),
        note=None,
        now=now,
    )
    assert pending.status is SubmissionCreateStatus.PENDING_LIMIT
    assert rate.status is SubmissionCreateStatus.RATE_LIMIT
    assert duplicate.status is SubmissionCreateStatus.DUPLICATE


@pytest.mark.asyncio
async def test_vytvor_navrh_typuje_rolling_timestamp_pro_postgres():
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = _SubmissionConn()

    await Daily18Queries.vytvor_navrh(
        FakePool(conn),
        guild_id=10,
        submitter_id=20,
        source=SubmissionSource(
            "holka", "redgifs", "Timestamp", "https://www.redgifs.com/watch/Timestamp"
        ),
        tags=(),
        note=None,
        now=now,
    )

    recent_sql, recent_args = next(
        call for call in conn.fetchval_calls if "created_at >=" in call[0]
    )
    assert "$3::timestamptz - INTERVAL '24 hours'" in recent_sql
    assert recent_args == (10, 20, now)


@pytest.mark.asyncio
async def test_queue_a_review_jsou_scopeovane_guildem_feedem_a_pending_stavem():
    conn = _SubmissionConn(submission_rows=[_submission_row()])
    rows = await Daily18Queries.cekajici_navrhy(
        FakePool(conn), guild_id=10, feed="holka", limit=999, offset=-5
    )
    assert len(rows) == 1
    queue_sql, queue_args = conn.fetch_calls[0]
    assert "guild_id=$1 AND feed=$2 AND status='pending'" in queue_sql
    assert "ORDER BY created_at, id" in queue_sql
    assert queue_args == (10, "holka", 25, 0)

    approved = await Daily18Queries.rozhodni_navrh(
        FakePool(conn),
        guild_id=10,
        submission_id=91,
        reviewer_id=30,
        approve=True,
        reason="ok",
    )
    review_sql, review_args = next(
        call for call in conn.fetchrow_calls if "UPDATE daily18_submissions" in call[0]
    )
    assert "guild_id=$1" in review_sql and "status='pending'" in review_sql
    assert review_args == (10, 91, 30, "approved", "ok")
    assert approved is not None


@pytest.mark.asyncio
async def test_schvaleny_vyber_a_posledni_source_nemeni_stav():
    conn = _SubmissionConn(
        submission_rows=[_submission_row(status="approved", reviewed_at=datetime.now(UTC))]
    )

    selected = await Daily18Queries.dalsi_schvaleny(conn, guild_id=10, feed="holka")
    assert selected is not None and selected.status is SubmissionStatus.APPROVED
    sql, args = conn.fetchrow_calls[0]
    assert "status='approved'" in sql and "ORDER BY reviewed_at, created_at, id" in sql
    assert "UPDATE" not in sql
    assert args == (10, "holka")

    conn.fetchval_result = "submission"
    assert (
        await Daily18Queries.posledni_source(conn, guild_id=10, feed="holka") is QueueSource.QUEUE
    )


@pytest.mark.asyncio
async def test_post_success_prepne_prave_jeden_approved_navrh_na_used():
    conn = FakeConn()

    await Daily18Queries.zapis_uspesny_post(
        conn,
        feed="holka",
        den=date(2026, 8, 11),
        automaticky=True,
        poradi=1,
        media_key="redgifs:AbC123",
        fact_key=None,
        message_id=1001,
        guild_id=10,
        channel_id=20,
        source_kind="submission",
        query=None,
        tags=("solo", "female"),
        submitter_id=20,
        submission_id=91,
    )

    used_sql, used_args = next(
        call for call in conn.fetchrow_calls if "UPDATE daily18_submissions" in call[0]
    )
    assert "status='approved'" in used_sql
    assert used_args == (10, 91, 1001)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transition, argument_overrides",
    [
        ({"feed": "kluk", "source_kind": "redgifs", "source_id": "AbC123", "submitter_id": 20}, {}),
        ({"feed": "holka", "source_kind": "redgifs", "source_id": "other", "submitter_id": 20}, {}),
        (
            {"feed": "holka", "source_kind": "redgifs", "source_id": "AbC123", "submitter_id": 21},
            {},
        ),
        (
            {"feed": "holka", "source_kind": "danbooru", "source_id": "123", "submitter_id": 20},
            {"media_key": "redgifs:AbC123"},
        ),
    ],
)
async def test_submission_post_identity_mismatch_rollbackne_used_i_ledger(
    transition, argument_overrides
):
    conn = FakeConn(submission_transition=transition)
    args = {
        "feed": "holka",
        "den": date(2026, 8, 11),
        "automaticky": True,
        "poradi": 1,
        "media_key": "redgifs:AbC123",
        "fact_key": None,
        "message_id": 1001,
        "guild_id": 10,
        "channel_id": 20,
        "source_kind": "submission",
        "query": None,
        "tags": ("solo",),
        "submitter_id": 20,
        "submission_id": 91,
    }
    args.update(argument_overrides)

    with pytest.raises(RuntimeError, match="neodpovida"):
        await Daily18Queries.zapis_uspesny_post(conn, **args)

    assert conn.transaction_rolled_back == 1
    assert not conn.execute_calls
    assert not conn.seen_pairs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_kind, submission_id",
    [("submission", None), ("redgifs", 91)],
)
async def test_submission_linkage_contract_rejects_ambiguous_arguments(source_kind, submission_id):
    with pytest.raises(ValueError, match="konzistentni"):
        await Daily18Queries.zapis_uspesny_post(
            FakeConn(),
            feed="holka",
            den=date(2026, 8, 11),
            automaticky=True,
            poradi=1,
            media_key="redgifs:AbC123",
            fact_key=None,
            message_id=1001,
            guild_id=10,
            channel_id=20,
            source_kind=source_kind,
            query=None,
            tags=(),
            submitter_id=20,
            submission_id=submission_id,
        )


@pytest.mark.asyncio
async def test_retence_exspiruje_a_anonymizuje_v_jedne_transakci():
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    conn = _SubmissionConn(update_counts=[2, 1, 3, 4, 2])

    result = await Daily18Queries.anonymizuj_navrhy(conn, now=now)

    assert result == SubmissionRetentionResult(2, 1, 3, 4, 2)
    assert conn.transaction_committed == 1
    all_sql = "\n".join(sql for sql, _args in conn.execute_calls)
    assert "created_at <= $1::timestamptz - INTERVAL '30 days'" in all_sql
    assert "COALESCE(reviewed_at, created_at) <= $1::timestamptz - INTERVAL '90 days'" in all_sql
    assert "review_reason='expired'" in all_sql
    assert "submitter_id=NULL" in all_sql
    assert "UPDATE daily18_posts" in all_sql
