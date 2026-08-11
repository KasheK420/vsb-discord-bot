from __future__ import annotations

from datetime import date

import pytest

from bot.database.queries.daily18_queries import Daily18Queries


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
    ):
        self.fetchval_result = fetchval_result
        self.fetch_rows = fetch_rows or []
        self.conflicting_pairs = conflicting_pairs or set()
        self.state_row = state_row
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
        return "SELECT 1"

    async def fetch(self, sql: str, *args):
        self.fetch_calls.append((sql, args))
        return self.fetch_rows

    async def fetchval(self, sql: str, *args):
        self.fetchval_calls.append((sql, args))
        return self.fetchval_result

    async def fetchrow(self, sql: str, *args):
        self.fetchrow_calls.append((sql, args))
        if "SELECT last_posted, paused" in sql:
            return self.state_row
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
        )

    assert conn.transaction_rolled_back == 1
