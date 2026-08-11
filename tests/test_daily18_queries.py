from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from bot.database.queries.daily18_queries import Daily18Queries
from bot.utils.daily18_rating import Daily18Post, VoteSummary


class _Transaction:
    def __init__(self, conn: FakeConn):
        self.conn = conn

    async def __aenter__(self):
        self.conn.transaction_entered += 1
        return self

    async def __aexit__(self, exc_type, _exc, _tb):
        if exc_type is None:
            self.conn.transaction_committed += 1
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
        retention_lock: bool = True,
        delete_count: int = 0,
    ):
        self.fetchval_result = fetchval_result
        self.fetch_rows = fetch_rows or []
        self.conflicting_pairs = conflicting_pairs or set()
        self.state_row = state_row
        self.post_row = post_row
        self.vote_row = vote_row
        self.retention_lock = retention_lock
        self.delete_count = delete_count
        self.execute_calls: list[tuple[str, tuple[object, ...]]] = []
        self.fetch_calls: list[tuple[str, tuple[object, ...]]] = []
        self.fetchval_calls: list[tuple[str, tuple[object, ...]]] = []
        self.fetchrow_calls: list[tuple[str, tuple[object, ...]]] = []
        self.seen_pairs: set[tuple[str, str]] = set()
        self.transaction_entered = 0
        self.transaction_committed = 0
        self.transaction_rolled_back = 0

    def transaction(self):
        return _Transaction(self)

    async def execute(self, sql: str, *args):
        self.execute_calls.append((sql, args))
        if "DELETE FROM daily18_votes" in sql:
            return f"DELETE {self.delete_count}"
        return "SELECT 1"

    async def fetch(self, sql: str, *args):
        self.fetch_calls.append((sql, args))
        return self.fetch_rows

    async def fetchval(self, sql: str, *args):
        self.fetchval_calls.append((sql, args))
        if "pg_try_advisory_xact_lock" in sql:
            return self.retention_lock
        return self.fetchval_result

    async def fetchrow(self, sql: str, *args):
        self.fetchrow_calls.append((sql, args))
        if "SELECT last_posted, paused" in sql:
            return self.state_row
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
async def test_schema_constraint_repair_nezameni_shodne_jmeno_z_jine_tabulky():
    conn = FakeConn()

    await Daily18Queries.ensure_schema(FakePool(conn))

    repair_sql = "\n".join(
        statement for statement, _args in conn.execute_calls if "pg_constraint" in statement
    )
    for table, constraint in (
        ("daily18_posts", "daily18_posts_feed_check"),
        ("daily18_posts", "daily18_posts_tags_array_check"),
        ("daily18_votes", "daily18_votes_vote_check"),
        ("daily18_votes", "daily18_votes_message_id_fkey"),
    ):
        expected = (
            f"conname = '{constraint}'\n" f"                  AND conrelid = '{table}'::regclass"
        )
        assert expected in repair_sql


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
    assert "CASE WHEN $3" in state_sql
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
