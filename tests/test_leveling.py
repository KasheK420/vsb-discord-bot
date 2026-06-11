"""
Unit tests for the new leveling + reaction-role cogs.

These cover the *pure* (Discord/DB-free) building blocks:

  * progress-bar percentage within a level band (progress_pct),
  * text progress bar rendering (render_bar),
  * leaderboard sort-column whitelisting (sort_key),
  * rank position computation against an in-memory fake pool (get_rank),
  * leaderboard ordering against the fake pool (leaderboard),
  * reaction-role custom_id round-trip (build/parse_custom_id),
  * reaction-role roles-JSON normalisation (parse_roles).

The leveling math reuses economy_queries' xp_to_level / level_to_xp, so we also
assert the band floors line up with the shared curve.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_leveling.py -v
"""

import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.reaction_roles_cog import build_custom_id, parse_custom_id  # noqa: E402
from bot.database.queries.economy_queries import level_to_xp, xp_to_level  # noqa: E402
from bot.database.queries.leveling_queries import (  # noqa: E402
    LevelingQueries,
    progress_pct,
    render_bar,
    sort_key,
)
from bot.database.queries.reaction_roles_queries import parse_roles  # noqa: E402

# --------------------------------------------------------------------------- #
# progress_pct
# --------------------------------------------------------------------------- #


def test_progress_pct_at_floor_is_zero():
    assert progress_pct(xp=200, current_floor=200, next_floor=450) == 0


def test_progress_pct_at_next_is_hundred():
    assert progress_pct(xp=450, current_floor=200, next_floor=450) == 100


def test_progress_pct_midpoint():
    # band 200..400, xp 300 -> 50%
    assert progress_pct(xp=300, current_floor=200, next_floor=400) == 50


def test_progress_pct_clamped():
    assert progress_pct(xp=100, current_floor=200, next_floor=400) == 0  # below floor
    assert progress_pct(xp=999, current_floor=200, next_floor=400) == 100  # above next


def test_progress_pct_degenerate_band():
    # next <= current -> treat as full
    assert progress_pct(xp=500, current_floor=500, next_floor=500) == 100


def test_progress_pct_uses_shared_curve_floors():
    # A user at xp == level_to_xp(level) should read 0% at the start of the band.
    level = 5
    floor = level_to_xp(level)
    nxt = level_to_xp(level + 1)
    assert xp_to_level(floor) == level
    assert progress_pct(xp=floor, current_floor=floor, next_floor=nxt) == 0


# --------------------------------------------------------------------------- #
# render_bar
# --------------------------------------------------------------------------- #


def test_render_bar_length_constant():
    for pct in (0, 1, 50, 99, 100):
        assert len(render_bar(pct, width=20)) == 20


def test_render_bar_empty_and_full():
    assert render_bar(0, width=10) == "░" * 10
    assert render_bar(100, width=10) == "█" * 10


def test_render_bar_half():
    bar = render_bar(50, width=10)
    assert bar.count("█") == 5
    assert bar.count("░") == 5


def test_render_bar_clamps_out_of_range():
    assert render_bar(-20, width=8) == "░" * 8
    assert render_bar(250, width=8) == "█" * 8


# --------------------------------------------------------------------------- #
# sort_key whitelist
# --------------------------------------------------------------------------- #


def test_sort_key_valid_passthrough():
    for c in ("xp", "points", "messages", "reactions_received", "level"):
        assert sort_key(c) == c


def test_sort_key_invalid_falls_back_to_xp():
    assert sort_key("; DROP TABLE xp_stats") == "xp"
    assert sort_key("nonsense") == "xp"
    assert sort_key("") == "xp"


# --------------------------------------------------------------------------- #
# reaction-role custom_id round trip
# --------------------------------------------------------------------------- #


def test_custom_id_round_trip():
    cid = build_custom_id(123456789012345678, 987654321098765432)
    assert parse_custom_id(cid) == (123456789012345678, 987654321098765432)


def test_parse_custom_id_rejects_foreign_ids():
    assert parse_custom_id("other:1:2") is None
    assert parse_custom_id("rr:1") is None  # wrong arity
    assert parse_custom_id("rr:abc:2") is None  # non-int
    assert parse_custom_id("") is None


# --------------------------------------------------------------------------- #
# reaction-role roles JSON normalisation
# --------------------------------------------------------------------------- #


def test_parse_roles_from_json_string():
    assert parse_roles('{"123": "Gamer", "456": "Student"}') == {
        "123": "Gamer",
        "456": "Student",
    }


def test_parse_roles_from_dict_coerces_str():
    assert parse_roles({123: "A", 456: 789}) == {"123": "A", "456": "789"}


def test_parse_roles_handles_garbage():
    assert parse_roles(None) == {}
    assert parse_roles("not json") == {}
    assert parse_roles("[1,2,3]") == {}  # not a dict
    assert parse_roles(42) == {}


# --------------------------------------------------------------------------- #
# In-memory fake asyncpg pool for get_rank / leaderboard (read-only paths)
# --------------------------------------------------------------------------- #


class _FakeConn:
    """Implements just the read queries LevelingQueries issues against a list of
    {user_id, xp, points, level, messages, reactions_received} rows."""

    def __init__(self, rows: list[dict]):
        self.rows = rows

    async def fetchrow(self, sql: str, *args):
        s = " ".join(sql.split())
        if s.startswith(
            "SELECT user_id, xp, points, level, messages, reactions_received FROM xp_stats WHERE user_id"
        ):
            uid = args[0]
            for r in self.rows:
                if r["user_id"] == uid:
                    return dict(r)
            return None
        return None

    async def fetchval(self, sql: str, *args):
        s = " ".join(sql.split())
        if s.startswith("SELECT count(*) FROM xp_stats WHERE"):
            # rank: count rows with col > value. Column embedded in SQL (whitelisted).
            col = s.split("WHERE")[1].split(">")[0].strip()
            threshold = args[0]
            return sum(1 for r in self.rows if r[col] > threshold)
        if s.startswith("SELECT count(*) FROM xp_stats"):
            return len(self.rows)
        if s.startswith("SELECT") and "FROM xp_stats WHERE user_id" in s:
            # get_rank's "SELECT <col> FROM xp_stats WHERE user_id=$1"
            col = s.split("SELECT")[1].split("FROM")[0].strip()
            uid = args[0]
            for r in self.rows:
                if r["user_id"] == uid:
                    return r[col]
            return None
        return None

    async def fetch(self, sql: str, *args):
        s = " ".join(sql.split())
        # leaderboard: ORDER BY <col> DESC, user_id ASC LIMIT $1 OFFSET $2
        col = s.split("ORDER BY")[1].split("DESC")[0].strip()
        limit = args[0]
        offset = args[1] if len(args) > 1 else 0
        ordered = sorted(self.rows, key=lambda r: (-r[col], r["user_id"]))
        return [dict(r) for r in ordered[offset : offset + limit]]


class _FakePool:
    def __init__(self, rows: list[dict]):
        self.rows = rows

    def acquire(self):
        conn = _FakeConn(self.rows)

        class _Acq:
            async def __aenter__(self_):
                return conn

            async def __aexit__(self_, *exc):
                return False

        return _Acq()


def _sample_rows():
    return [
        {
            "user_id": 1,
            "xp": 5000,
            "points": 10,
            "level": 10,
            "messages": 100,
            "reactions_received": 5,
        },
        {
            "user_id": 2,
            "xp": 200,
            "points": 999,
            "level": 2,
            "messages": 40,
            "reactions_received": 0,
        },
        {
            "user_id": 3,
            "xp": 800,
            "points": 50,
            "level": 4,
            "messages": 60,
            "reactions_received": 2,
        },
        {"user_id": 4, "xp": 0, "points": 0, "level": 1, "messages": 0, "reactions_received": 0},
    ]


def test_get_rank_by_xp():
    pool = _FakePool(_sample_rows())

    async def run():
        return (
            await LevelingQueries.get_rank(pool, 1, by="xp"),  # highest xp -> #1
            await LevelingQueries.get_rank(pool, 3, by="xp"),  # 2nd highest -> #2
            await LevelingQueries.get_rank(pool, 2, by="xp"),  # #3
            await LevelingQueries.get_rank(pool, 4, by="xp"),  # #4
        )

    assert asyncio.run(run()) == (1, 2, 3, 4)


def test_get_rank_by_points_differs():
    pool = _FakePool(_sample_rows())

    async def run():
        # user 2 has the most points despite low xp -> rank #1 by points
        return await LevelingQueries.get_rank(pool, 2, by="points")

    assert asyncio.run(run()) == 1


def test_get_rank_unknown_user_is_none():
    pool = _FakePool(_sample_rows())
    assert asyncio.run(LevelingQueries.get_rank(pool, 999, by="xp")) is None


def test_get_rank_none_pool_is_none():
    assert asyncio.run(LevelingQueries.get_rank(None, 1, by="xp")) is None


def test_leaderboard_orders_by_xp_desc():
    pool = _FakePool(_sample_rows())
    rows = asyncio.run(LevelingQueries.leaderboard(pool, by="xp", limit=10))
    assert [r["user_id"] for r in rows] == [1, 3, 2, 4]


def test_leaderboard_orders_by_points_desc():
    pool = _FakePool(_sample_rows())
    rows = asyncio.run(LevelingQueries.leaderboard(pool, by="points", limit=10))
    assert [r["user_id"] for r in rows] == [2, 3, 1, 4]


def test_leaderboard_respects_limit():
    pool = _FakePool(_sample_rows())
    rows = asyncio.run(LevelingQueries.leaderboard(pool, by="xp", limit=2))
    assert [r["user_id"] for r in rows] == [1, 3]


def test_leaderboard_none_pool_is_empty():
    assert asyncio.run(LevelingQueries.leaderboard(None, by="xp", limit=10)) == []


def test_total_users_none_pool_is_zero():
    assert asyncio.run(LevelingQueries.total_users(None)) == 0


def test_total_users_counts_rows():
    pool = _FakePool(_sample_rows())
    assert asyncio.run(LevelingQueries.total_users(pool)) == 4


# --------------------------------------------------------------------------- #
# leaderboard paging (offset)
# --------------------------------------------------------------------------- #


def test_leaderboard_offset_pages_through_results():
    pool = _FakePool(_sample_rows())
    # by xp the full order is [1, 3, 2, 4]
    page0 = asyncio.run(LevelingQueries.leaderboard(pool, by="xp", limit=2, offset=0))
    page1 = asyncio.run(LevelingQueries.leaderboard(pool, by="xp", limit=2, offset=2))
    assert [r["user_id"] for r in page0] == [1, 3]
    assert [r["user_id"] for r in page1] == [2, 4]


def test_leaderboard_offset_past_end_is_empty():
    pool = _FakePool(_sample_rows())
    rows = asyncio.run(LevelingQueries.leaderboard(pool, by="xp", limit=10, offset=100))
    assert rows == []


def test_leaderboard_negative_offset_clamped_to_zero():
    pool = _FakePool(_sample_rows())
    rows = asyncio.run(LevelingQueries.leaderboard(pool, by="xp", limit=2, offset=-5))
    assert [r["user_id"] for r in rows] == [1, 3]


def test_leaderboard_offset_none_pool_is_empty():
    assert asyncio.run(LevelingQueries.leaderboard(None, by="xp", limit=10, offset=5)) == []


# --------------------------------------------------------------------------- #
# _build_leaderboard_embed (cog-level: paging, highlight, empty / no-DB states)
# --------------------------------------------------------------------------- #


def _make_cog_with_pool(pool):
    """Build a LevelingCog without invoking discord.py machinery, and point the
    shared database_service.pool at the given fake pool for the duration."""
    import bot.cogs.leveling_cog as lc
    from bot.database.database_service import database_service

    cog = lc.LevelingCog.__new__(lc.LevelingCog)  # skip __init__ (needs a Bot)
    cog.bot = None
    cog.embed_logger = None
    database_service.pool = pool
    return cog


def _restore_pool():
    from bot.database.database_service import database_service

    database_service.pool = None


def test_build_leaderboard_embed_no_db():
    cog = _make_cog_with_pool(None)
    try:
        embed, page, count = asyncio.run(cog._build_leaderboard_embed("xp"))
        assert "Databáze není dostupná" in embed.description
        assert (page, count) == (0, 1)
    finally:
        _restore_pool()


def test_build_leaderboard_embed_empty():
    cog = _make_cog_with_pool(_FakePool([]))
    try:
        embed, page, count = asyncio.run(cog._build_leaderboard_embed("xp"))
        assert "Buď první" in embed.description
        assert count == 1
    finally:
        _restore_pool()


def test_build_leaderboard_embed_highlights_invoker():
    cog = _make_cog_with_pool(_FakePool(_sample_rows()))
    try:
        embed, _page, _count = asyncio.run(
            cog._build_leaderboard_embed("xp", page=0, highlight_user_id=3)
        )
        # the invoker's line is prefixed with the marker
        assert "➤ " in embed.description
        assert "<@3>" in embed.description
    finally:
        _restore_pool()


def test_build_leaderboard_embed_paging_and_offpage_footer():
    # 15 users -> two pages of 10; invoker is last (lowest xp), off page 0
    rows = [
        {
            "user_id": i,
            "xp": (100 - i) * 10,
            "points": 0,
            "level": 1,
            "messages": 0,
            "reactions_received": 0,
        }
        for i in range(1, 16)
    ]
    cog = _make_cog_with_pool(_FakePool(rows))
    try:
        embed, page, count = asyncio.run(
            cog._build_leaderboard_embed("xp", page=0, highlight_user_id=15)
        )
        assert count == 2 and page == 0
        # invoker (#15) is not on page 0 -> footer reveals their position
        assert "Tvoje pozice: #15" in embed.footer.text
        # clamps an over-large page back to the last valid page
        embed2, page2, _ = asyncio.run(
            cog._build_leaderboard_embed("xp", page=99, highlight_user_id=15)
        )
        assert page2 == 1
        assert "<@15>" in embed2.description
    finally:
        _restore_pool()
