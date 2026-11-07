"""
Tests for shop purchase atomicity (`ShopQueries.purchase` + `/shop buy`).

A purchase used to consist of two independent transactions: the cog first deducted
points (`EconomyQueries.spend_points`) and *then* separately created the order. When
the second step failed, the user paid and got nothing - and the compensating
"refund" in the cog failed for the same reason as the step it was meant to fix. The
tests below simulate this scenario and ensure payment and order live in one
transaction.

Fake pool: the repo uses `_FakePool` from `tests/test_economy.py` for DB-free tests,
which dispatches by SQL prefix. That is too coarse for the shop, so here is a more
faithful variant (`_FakeShopPool`) with three extra properties without which these
tests would verify nothing:

  * **rollback** - the transaction keeps an undo log and unwinds it backwards on
    an exception; without it "the second step failed" could not be told apart
    from "nothing happened" (a global snapshot would not work, it would overwrite
    a concurrent transaction committed in the meantime),
  * **row locks** - `SELECT ... FOR UPDATE` holds an asyncio lock until the end of
    the transaction, so two concurrent coroutines are serialized as in Postgres,
  * **unknown query = AssertionError** instead of silently ignoring it.

**What it still is not:** the fake does not run SQL. It does not verify syntax,
types, CHECK/FK constraints, real Postgres isolation, or that `FOR UPDATE` hits the
right row - only that the code *takes* those locks and in which order it calls the
individual steps. Real transaction behavior is only verified by a test against a
real DB.
"""

import asyncio
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.database.queries.shop_queries import (
    InsufficientPoints,
    InsufficientStock,
    ItemNotFound,
    ShopQueries,
)

# --------------------------------------------------------------------------- #
# Fake asyncpg pool with rollback and row locks
# --------------------------------------------------------------------------- #


class _DBDown(Exception):
    """Simulates a connection drop mid-transaction (bot restart / DB outage)."""


class _FakeShopConn:
    def __init__(self, pool: "_FakeShopPool"):
        self.pool = pool
        self._held: set = set()
        self._undo: list | None = None

    # --- transaction -------------------------------------------------------
    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self_):
                conn._undo = []
                return conn

            async def __aexit__(self_, exc_type, exc, tb):
                if exc_type is not None:
                    # ROLLBACK: unwind only our own writes (a global snapshot would
                    # also discard what a concurrent transaction committed meanwhile).
                    for fn in reversed(conn._undo or []):
                        fn()
                conn._undo = None
                conn.release_locks()
                return False

        return _Tx()

    def _record(self, undo):
        if self._undo is not None:
            self._undo.append(undo)

    def release_locks(self):
        for key in self._held:
            self.pool.locks[key].release()
        self._held.clear()

    async def _lock(self, key):
        if key in self._held:
            return
        lock = self.pool.locks.setdefault(key, asyncio.Lock())
        await lock.acquire()
        self._held.add(key)

    async def _guard(self, sql: str):
        # Coroutine switch point - without it concurrent purchases would never interleave.
        await asyncio.sleep(0)
        if self.pool.dead:
            raise _DBDown("connection is closed")
        if self.pool.fail_on and self.pool.fail_on in sql:
            # Connection gone: everything else (including any refund) fails too.
            self.pool.dead = True
            raise _DBDown(f"connection lost during: {self.pool.fail_on}")

    # --- SQL ---------------------------------------------------------------
    async def execute(self, sql: str, *args):
        s = " ".join(sql.split())
        await self._guard(s)
        if s.startswith("INSERT INTO xp_stats"):
            uid = args[0]
            if uid not in self.pool.wallets:
                self.pool.wallets[uid] = {"user_id": uid, "points": 0, "xp": 0, "level": 1}
                self._record(lambda: self.pool.wallets.pop(uid, None))
        elif s.startswith("UPDATE xp_stats SET points = points - $2"):
            uid, amount = args[0], args[1]
            self.pool.wallets[uid]["points"] -= amount
            self._record(
                lambda: self.pool.wallets[uid].__setitem__(
                    "points", self.pool.wallets[uid]["points"] + amount
                )
            )
        elif s.startswith("UPDATE xp_stats SET points = points + $2"):
            # adjust_points (old two-step flow) - delta may be negative
            uid, delta = args[0], args[1]
            self.pool.wallets[uid]["points"] += delta
            self._record(
                lambda: self.pool.wallets[uid].__setitem__(
                    "points", self.pool.wallets[uid]["points"] - delta
                )
            )
        elif s.startswith("UPDATE shop_items SET stock = stock - $2"):
            iid, q = args[0], args[1]
            self.pool.items[iid]["stock"] -= q
            self._record(
                lambda: self.pool.items[iid].__setitem__("stock", self.pool.items[iid]["stock"] + q)
            )
        elif s.startswith("INSERT INTO xp_events"):
            ev = {"user_id": args[0], "delta_points": args[1], "meta": args[2]}
            self.pool.events.append(ev)
            self._record(lambda: self.pool.events.remove(ev))
        else:
            raise AssertionError(f"neočekávaný SQL v execute(): {s}")

    async def fetchrow(self, sql: str, *args):
        s = " ".join(sql.split())
        await self._guard(s)
        if s.startswith("SELECT id,name,price,stock FROM shop_items WHERE id=$1 FOR UPDATE"):
            await self._lock(("item", args[0]))
            item = self.pool.items.get(args[0])
            return dict(item) if item else None
        if s.startswith("SELECT id,name,price,stock,description FROM shop_items WHERE id=$1"):
            item = self.pool.items.get(args[0])
            return dict(item) if item else None
        if s.startswith("SELECT points FROM xp_stats WHERE user_id=$1 FOR UPDATE"):
            await self._lock(("wallet", args[0]))
            w = self.pool.wallets.get(args[0])
            return {"points": w["points"]} if w else None
        if s.startswith("SELECT * FROM xp_stats WHERE user_id=$1"):
            w = self.pool.wallets.get(args[0])
            return dict(w) if w else None
        if s.startswith("INSERT INTO shop_orders"):
            self.pool.next_order_id += 1
            oid = self.pool.next_order_id
            order = {
                "id": oid,
                "user_id": args[0],
                "item_id": args[1],
                "qty": args[2],
                "total_price": args[3],
            }
            self.pool.orders.append(order)
            # the sequence is not rolled back (same as BIGSERIAL) - only the row goes away
            self._record(lambda: self.pool.orders.remove(order))
            return {"id": oid}
        raise AssertionError(f"neočekávaný SQL ve fetchrow(): {s}")


class _FakeShopPool:
    def __init__(self):
        self.items: dict = {}
        self.wallets: dict = {}
        self.orders: list = []
        self.events: list = []
        self.locks: dict = {}
        self.next_order_id = 0
        self.fail_on: str | None = None
        self.dead = False

    # --- test helpers ------------------------------------------------------
    def add_item(self, item_id, price, stock, name="Tričko"):
        self.items[item_id] = {
            "id": item_id,
            "name": name,
            "price": price,
            "stock": stock,
            "description": None,
        }

    def add_wallet(self, user_id, points):
        self.wallets[user_id] = {"user_id": user_id, "points": points, "xp": 0, "level": 1}

    def acquire(self):
        conn = _FakeShopConn(self)

        class _Acq:
            async def __aenter__(self_):
                return conn

            async def __aexit__(self_, *exc):
                conn.release_locks()
                return False

        return _Acq()


# --------------------------------------------------------------------------- #
# Fake Discord interaction for the cog test
# --------------------------------------------------------------------------- #


class _FakeUser:
    def __init__(self, uid):
        self.id = uid
        self.mention = f"<@{uid}>"

    def __str__(self):
        return f"user{self.id}"


class _FakeInteraction:
    def __init__(self, uid):
        self.user = _FakeUser(uid)
        self.guild = None  # DM -> the announcement embed is skipped
        self.sent: list = []
        itx = self

        class _Resp:
            async def defer(self_, **kw):
                itx.deferred = True

        class _Followup:
            async def send(self_, content=None, **kw):
                itx.sent.append(content)

        self.deferred = False
        self.response = _Resp()
        self.followup = _Followup()


def _bare_shop_cog():
    from bot.cogs.shop_cog import ShopCog

    cog = ShopCog.__new__(ShopCog)
    cog.bot = None
    cog.embed_logger = None
    cog.announce_id = 0
    cog.admin_role_id = 0
    return cog


async def _run_buy(cog, itx, item_id, qty=1):
    from bot.cogs.shop_cog import ShopCog

    await ShopCog.shop_buy.callback(cog, itx, item_id, qty)


# --------------------------------------------------------------------------- #
# 1) Successful purchase
# --------------------------------------------------------------------------- #


def test_purchase_debits_points_and_creates_order():
    pool = _FakeShopPool()
    pool.add_item(1, price=30, stock=5)
    pool.add_wallet(77, 100)

    res = asyncio.run(ShopQueries.purchase(pool, 77, 1, 2))

    assert res["total"] == 60
    assert res["order_id"] == 1
    assert res["points_left"] == 40
    assert pool.wallets[77]["points"] == 40  # points deducted
    assert pool.items[1]["stock"] == 3  # stock reduced
    assert len(pool.orders) == 1  # order exists
    assert pool.orders[0] == {
        "id": 1,
        "user_id": 77,
        "item_id": 1,
        "qty": 2,
        "total_price": 60,
    }
    # the payment is traceable in xp_events
    assert pool.events == [{"user_id": 77, "delta_points": -60, "meta": "shop:buy:item#1x2"}]


def test_cog_buy_reports_order_and_balance():
    import bot.cogs.shop_cog as shop_cog

    pool = _FakeShopPool()
    pool.add_item(4, price=25, stock=2)
    pool.add_wallet(9, 100)
    old = shop_cog.database_service.pool
    shop_cog.database_service.pool = pool
    try:
        itx = _FakeInteraction(9)
        asyncio.run(_run_buy(_bare_shop_cog(), itx, 4, 1))
    finally:
        shop_cog.database_service.pool = old

    assert pool.wallets[9]["points"] == 75
    assert len(pool.orders) == 1
    assert "Objednávka **#1**" in itx.sent[0]
    assert "75" in itx.sent[0]  # balance in the message


# --------------------------------------------------------------------------- #
# 2) A failed second step must not leave points deducted
#    (this test fails on the old two-transaction code - the points were committed
#     and the "refund" failed on the same outage)
# --------------------------------------------------------------------------- #


def test_failed_order_insert_rolls_back_the_payment():
    pool = _FakeShopPool()
    pool.add_item(1, price=50, stock=3)
    pool.add_wallet(77, 200)
    pool.fail_on = "INSERT INTO shop_orders"  # DB dies exactly between payment and order

    async def run():
        with pytest.raises(_DBDown):
            await ShopQueries.purchase(pool, 77, 1, 1)

    asyncio.run(run())

    assert pool.wallets[77]["points"] == 200  # not a single point more/less
    assert pool.items[1]["stock"] == 3
    assert pool.orders == []
    assert pool.events == []


def test_cog_buy_does_not_charge_when_order_fails():
    """Run through the whole /shop buy command: the user gets a clear message
    and their balance is untouched. The fake pool stays 'dead' after the first
    failure, so any compensating transaction (the old refund) fails too - exactly
    as in a real DB outage."""
    import bot.cogs.shop_cog as shop_cog

    pool = _FakeShopPool()
    pool.add_item(2, price=40, stock=1)
    pool.add_wallet(55, 120)
    pool.fail_on = "INSERT INTO shop_orders"

    old = shop_cog.database_service.pool
    shop_cog.database_service.pool = pool
    try:
        itx = _FakeInteraction(55)
        asyncio.run(_run_buy(_bare_shop_cog(), itx, 2, 1))
    finally:
        shop_cog.database_service.pool = old

    assert pool.wallets[55]["points"] == 120, "uživatel zaplatil a nedostal zboží"
    assert pool.orders == []
    assert pool.items[2]["stock"] == 1
    assert len(itx.sent) == 1
    assert "nezdařila" in itx.sent[0]


# --------------------------------------------------------------------------- #
# 3) Not enough points / stock / unknown item - clear rejection
# --------------------------------------------------------------------------- #


def test_purchase_over_balance_is_rejected_and_changes_nothing():
    pool = _FakeShopPool()
    pool.add_item(1, price=100, stock=5)
    pool.add_wallet(77, 150)

    async def run():
        with pytest.raises(InsufficientPoints):
            await ShopQueries.purchase(pool, 77, 1, 2)  # 200 > 150

    asyncio.run(run())

    assert pool.wallets[77]["points"] == 150
    assert pool.items[1]["stock"] == 5
    assert pool.orders == []
    assert pool.events == []


def test_purchase_rejects_missing_item_bad_qty_and_stock():
    pool = _FakeShopPool()
    pool.add_item(1, price=10, stock=1)
    pool.add_wallet(77, 1000)

    async def run():
        with pytest.raises(ItemNotFound):
            await ShopQueries.purchase(pool, 77, 999, 1)
        with pytest.raises(InsufficientStock):
            await ShopQueries.purchase(pool, 77, 1, 5)
        with pytest.raises(ValueError):
            await ShopQueries.purchase(pool, 77, 1, 0)
        with pytest.raises(RuntimeError):  # DB down
            await ShopQueries.purchase(None, 77, 1, 1)

    asyncio.run(run())
    assert pool.wallets[77]["points"] == 1000
    assert pool.orders == []


def test_purchase_without_wallet_row_is_insufficient_not_crash():
    """A user who has never written anything has no row in xp_stats. It must not
    crash on None - it must result in 'not enough points'."""
    pool = _FakeShopPool()
    pool.add_item(1, price=10, stock=1)

    async def run():
        with pytest.raises(InsufficientPoints):
            await ShopQueries.purchase(pool, 12345, 1, 1)

    asyncio.run(run())
    assert pool.orders == []


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("no_item", "Položka nenalezena."),
        ("no_stock", "Nedostatečná zásoba."),
        ("no_points", "Nedostatek bodů."),
        ("bad_qty", "Množství musí být kladné."),
    ],
)
def test_cog_buy_messages_stay_human_readable(scenario, expected):
    import bot.cogs.shop_cog as shop_cog

    pool = _FakeShopPool()
    pool.add_item(1, price=100, stock=1)
    pool.add_wallet(5, 50)
    item_id, qty = 1, 1
    if scenario == "no_item":
        item_id = 999
    elif scenario == "no_stock":
        qty = 9
        pool.add_wallet(5, 100_000)
    elif scenario == "bad_qty":
        qty = 0

    old = shop_cog.database_service.pool
    shop_cog.database_service.pool = pool
    try:
        itx = _FakeInteraction(5)
        asyncio.run(_run_buy(_bare_shop_cog(), itx, item_id, qty))
    finally:
        shop_cog.database_service.pool = old

    assert itx.sent == [expected]
    assert pool.orders == []


# --------------------------------------------------------------------------- #
# 4) Concurrency - the same points or the same item must not be sold twice
# --------------------------------------------------------------------------- #


def test_concurrent_purchases_of_different_items_do_not_double_spend():
    """Two concurrent purchases of *different* items from one wallet.

    This is the strict version of the double-spend test: the item lock does not
    help here (each coroutine holds a different one), so only
    `SELECT points ... FOR UPDATE` on the wallet inside the same transaction holds
    up. Verified that the variant without that lock (reading the balance without
    FOR UPDATE) goes negative in this test: -20 points and two orders.
    """
    pool = _FakeShopPool()
    pool.add_item(1, price=60, stock=5)
    pool.add_item(2, price=60, stock=5)
    pool.add_wallet(77, 100)

    async def run():
        return await asyncio.gather(
            ShopQueries.purchase(pool, 77, 1, 1),
            ShopQueries.purchase(pool, 77, 2, 1),
            return_exceptions=True,
        )

    results = asyncio.run(run())
    ok = [r for r in results if isinstance(r, dict)]
    failed = [r for r in results if isinstance(r, Exception)]

    assert len(ok) == 1, results
    assert len(failed) == 1 and isinstance(failed[0], InsufficientPoints)
    assert pool.wallets[77]["points"] == 40
    assert pool.wallets[77]["points"] >= 0
    assert len(pool.orders) == 1


def test_concurrent_purchases_do_not_double_spend_points():
    """Two purchases of the same item 'at once' from one account: not enough for both.

    Note: the item lock alone is enough here (both coroutines touch the same
    shop_items row), so this test by itself does not reveal a missing wallet
    lock - that is what the test above is for.
    """
    pool = _FakeShopPool()
    pool.add_item(1, price=60, stock=5)
    pool.add_wallet(77, 100)

    async def run():
        return await asyncio.gather(
            ShopQueries.purchase(pool, 77, 1, 1),
            ShopQueries.purchase(pool, 77, 1, 1),
            return_exceptions=True,
        )

    results = asyncio.run(run())
    ok = [r for r in results if isinstance(r, dict)]
    failed = [r for r in results if isinstance(r, Exception)]

    assert len(ok) == 1, results
    assert len(failed) == 1 and isinstance(failed[0], InsufficientPoints)
    assert pool.wallets[77]["points"] == 40
    assert len(pool.orders) == 1
    assert pool.items[1]["stock"] == 4


def test_concurrent_purchases_do_not_oversell_stock():
    pool = _FakeShopPool()
    pool.add_item(1, price=10, stock=1)
    pool.add_wallet(1, 1000)
    pool.add_wallet(2, 1000)

    async def run():
        return await asyncio.gather(
            ShopQueries.purchase(pool, 1, 1, 1),
            ShopQueries.purchase(pool, 2, 1, 1),
            return_exceptions=True,
        )

    results = asyncio.run(run())
    ok = [r for r in results if isinstance(r, dict)]
    failed = [r for r in results if isinstance(r, Exception)]

    assert len(ok) == 1, results
    assert isinstance(failed[0], InsufficientStock)
    assert pool.items[1]["stock"] == 0
    assert len(pool.orders) == 1
    # exactly the one who got the item paid
    paid = [uid for uid in (1, 2) if pool.wallets[uid]["points"] == 990]
    assert paid == [pool.orders[0]["user_id"]]


def test_many_concurrent_purchases_spend_exactly_the_balance():
    """10 concurrent purchases of 30 points with a balance of 100 -> exactly 3 succeed."""
    pool = _FakeShopPool()
    pool.add_item(1, price=30, stock=100)
    pool.add_wallet(77, 100)

    async def run():
        return await asyncio.gather(
            *[ShopQueries.purchase(pool, 77, 1, 1) for _ in range(10)],
            return_exceptions=True,
        )

    results = asyncio.run(run())
    ok = [r for r in results if isinstance(r, dict)]
    assert len(ok) == 3
    assert pool.wallets[77]["points"] == 10
    assert len(pool.orders) == 3
    assert pool.items[1]["stock"] == 97
    assert sorted(o["id"] for o in pool.orders) == [1, 2, 3]
