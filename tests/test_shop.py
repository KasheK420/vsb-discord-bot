"""
Testy atomicity nákupu v shopu (`ShopQueries.purchase` + `/shop buy`).

Dřív se nákup skládal ze dvou nezávislých transakcí: cog nejdřív strhl body
(`EconomyQueries.spend_points`) a *potom* zvlášť založil objednávku. Když druhý
krok selhal, uživatel zaplatil a nedostal nic — a kompenzační "refund" v cogu
selhal ze stejného důvodu jako krok, který měl napravit. Testy níž tenhle scénář
simulují a hlídají, že platba i objednávka žijí v jedné transakci.

Fake pool: v repu se pro DB-free testy používá `_FakePool` z `tests/test_economy.py`,
který dispatchuje podle prefixu SQL. Ten je pro shop moc hrubý, takže tu je jeho
poctivější varianta (`_FakeShopPool`) se třemi vlastnostmi navíc, bez kterých by
tyhle testy nic neověřovaly:

  * **rollback** — transakce si vede undo-log a při výjimce ho odvine pozpátku;
    bez toho by "selhal druhý krok" nešlo odlišit od "nic se nestalo" (globální
    snapshot by nešel, přepsal by mezitím commitnutou souběžnou transakci),
  * **zámky řádků** — `SELECT ... FOR UPDATE` drží asyncio zámek do konce
    transakce, takže dvě souběžné korutiny se serializují jako v Postgresu,
  * **neznámý dotaz = AssertionError** místo tichého ignorování.

**Co to pořád není:** fake nespouští SQL. Neověří syntaxi, typy, CHECK/FK
constrainty, skutečnou izolaci Postgresu ani to, že `FOR UPDATE` sedí na správném
řádku — jen to, že kód ty zámky *vezme* a v jakém pořadí volá jednotlivé kroky.
Skutečné chování transakce ověří až test proti reálné DB.
"""

import asyncio
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.database.queries.shop_queries import (  # noqa: E402
    InsufficientPoints,
    InsufficientStock,
    ItemNotFound,
    ShopQueries,
)

# --------------------------------------------------------------------------- #
# Fake asyncpg pool s rollbackem a zámky řádků
# --------------------------------------------------------------------------- #


class _DBDown(Exception):
    """Simuluje pád spojení uprostřed transakce (restart bota / výpadek DB)."""


class _FakeShopConn:
    def __init__(self, pool: "_FakeShopPool"):
        self.pool = pool
        self._held: set = set()
        self._undo: list | None = None

    # --- transakce ---------------------------------------------------------
    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self_):
                conn._undo = []
                return conn

            async def __aexit__(self_, exc_type, exc, tb):
                if exc_type is not None:
                    # ROLLBACK: odvineme jen vlastní zápisy (globální snapshot by
                    # zahodil i to, co mezitím commitla souběžná transakce).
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
        # Bod přepnutí korutin — bez něj by se souběžné nákupy nikdy neproložily.
        await asyncio.sleep(0)
        if self.pool.dead:
            raise _DBDown("connection is closed")
        if self.pool.fail_on and self.pool.fail_on in sql:
            # Spojení odešlo: všechno další (včetně případného refundu) taky selže.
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
            # adjust_points (starý dvoukrokový průchod) — delta může být záporná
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
            # sekvence se při rollbacku nevrací (stejně jako BIGSERIAL) — mizí jen řádek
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

    # --- pomůcky pro testy -------------------------------------------------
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
# Fake Discord interakce pro test cogu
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
        self.guild = None  # DM -> oznamovací embed se přeskočí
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
# 1) Úspěšný nákup
# --------------------------------------------------------------------------- #


def test_purchase_debits_points_and_creates_order():
    pool = _FakeShopPool()
    pool.add_item(1, price=30, stock=5)
    pool.add_wallet(77, 100)

    res = asyncio.run(ShopQueries.purchase(pool, 77, 1, 2))

    assert res["total"] == 60
    assert res["order_id"] == 1
    assert res["points_left"] == 40
    assert pool.wallets[77]["points"] == 40  # body strženy
    assert pool.items[1]["stock"] == 3  # sklad snížen
    assert len(pool.orders) == 1  # objednávka existuje
    assert pool.orders[0] == {
        "id": 1,
        "user_id": 77,
        "item_id": 1,
        "qty": 2,
        "total_price": 60,
    }
    # platba je dohledatelná v xp_events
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
    assert "75" in itx.sent[0]  # zůstatek v hlášce


# --------------------------------------------------------------------------- #
# 2) Selhání druhého kroku nesmí nechat stržené body
#    (na starém dvoutransakčním kódu tenhle test padá — body byly commitnuté
#     a "refund" selhal na stejném výpadku)
# --------------------------------------------------------------------------- #


def test_failed_order_insert_rolls_back_the_payment():
    pool = _FakeShopPool()
    pool.add_item(1, price=50, stock=3)
    pool.add_wallet(77, 200)
    pool.fail_on = "INSERT INTO shop_orders"  # DB umře přesně mezi platbou a objednávkou

    async def run():
        with pytest.raises(_DBDown):
            await ShopQueries.purchase(pool, 77, 1, 1)

    asyncio.run(run())

    assert pool.wallets[77]["points"] == 200  # ani bod navíc/míň
    assert pool.items[1]["stock"] == 3
    assert pool.orders == []
    assert pool.events == []


def test_cog_buy_does_not_charge_when_order_fails():
    """Průchod celým příkazem /shop buy: uživatel dostane srozumitelnou hlášku
    a jeho zůstatek je nedotčený. Fake pool po prvním selhání zůstane 'mrtvý',
    takže případná kompenzační transakce (starý refund) taky selže — přesně jako
    při reálném výpadku DB."""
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
# 3) Nedostatek bodů / zásob / neznámá položka — srozumitelné odmítnutí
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
    """Uživatel, který nikdy nic nenapsal, nemá řádek v xp_stats. Nesmí to
    spadnout na None — musí přijít 'nedostatek bodů'."""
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
# 4) Souběh — tytéž body ani tentýž kus zboží se nesmí prodat dvakrát
# --------------------------------------------------------------------------- #


def test_concurrent_purchases_of_different_items_do_not_double_spend():
    """Dva souběžné nákupy *různých* položek z jedné peněženky.

    Tohle je ostrá verze testu na double-spend: zámek na položce tu nepomůže
    (každá korutina drží jinou), takže obstojí jen `SELECT points ... FOR UPDATE`
    na peněžence uvnitř téže transakce. Ověřeno, že varianta bez toho zámku
    (čtení zůstatku bez FOR UPDATE) tímhle testem projde do mínusu: -20 bodů
    a dvě objednávky.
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
    """Dva nákupy téže položky 'najednou' z jednoho účtu: na oba peníze nejsou.

    Pozn.: tady stačí i zámek na položce (obě korutiny sahají na stejný řádek
    shop_items), takže sám o sobě tenhle test chybějící zámek peněženky
    neodhalí — od toho je test výš.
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
    # zaplatil právě ten, kdo zboží dostal
    paid = [uid for uid in (1, 2) if pool.wallets[uid]["points"] == 990]
    assert paid == [pool.orders[0]["user_id"]]


def test_many_concurrent_purchases_spend_exactly_the_balance():
    """10 souběžných nákupů po 30 bodech se zůstatkem 100 -> projdou právě 3."""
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
