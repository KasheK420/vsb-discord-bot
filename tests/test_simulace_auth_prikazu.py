"""
Simulation of the staff `/auth` commands — a full pass through the handler, without Discord.

Why this file exists: re-verification is the only bot operation that touches
thousands of people at once, and in August 2026 it went badly. Unit tests cover
the pure functions (`next_wave_action`, `sso_managed_role_ids`), but nothing
covered the **body** of `purge_processor` and `campaign_control` — and that is
exactly where the bugs found in review were: pausing did not stop the batch in
progress, and ending the campaign could trigger public mentions of people in the
channel.

So this file does not run pure functions but the **real handlers** against a
fake Discord and a fake pool, and checks what would actually happen: whose roles
were removed, who got a message, what was written to the database.

It is not a replacement for a run against a live server — the fake pool does not
verify SQL. It verifies control flow and side effects, which is exactly the
layer where those bugs were.
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.auth_management_cog import AuthManagementCog

# --------------------------------------------------------------------------- #
# Fake Discord
# --------------------------------------------------------------------------- #


class FakeRole:
    def __init__(self, rid: int, name: str = "role"):
        self.id = rid
        self.name = name

    def __repr__(self) -> str:  # more readable output when a test fails
        return f"<Role {self.name}#{self.id}>"


class FakePerms:
    def __init__(self, administrator=False, manage_guild=False, ban_members=False):
        self.administrator = administrator
        self.manage_guild = manage_guild
        self.ban_members = ban_members


class FakeMember:
    def __init__(self, mid: int, roles=(), perms: FakePerms | None = None):
        self.id = mid
        self.roles = list(roles)
        self.guild_permissions = perms or FakePerms()
        self.removed: list[FakeRole] = []
        self.added: list[FakeRole] = []
        self.mention = f"<@{mid}>"
        # Filled in by `build_cog` — handlers read `member.guild` for roles.
        self.guild = None

    async def remove_roles(self, *roles, reason=None):
        for r in roles:
            if r in self.roles:
                self.roles.remove(r)
        self.removed.extend(roles)

    async def add_roles(self, *roles, reason=None):
        self.roles.extend(roles)
        self.added.extend(roles)


class FakeGuild:
    def __init__(self, members: dict[int, FakeMember], roles: dict[int, FakeRole] | None = None):
        self._members = members
        self._roles = roles or {}
        self.default_role = FakeRole(1, "@everyone")

    def get_member(self, mid: int):
        return self._members.get(int(mid))

    def get_role(self, rid: int):
        return self._roles.get(int(rid))

    def get_channel(self, cid: int):
        return None


class FakeUser:
    """DM recipient. `fail` simulates closed direct messages."""

    def __init__(self, uid: int, fail: bool = False):
        self.id = uid
        self.fail = fail
        self.dms: list = []

    async def send(self, *args, **kwargs):
        if self.fail:
            raise RuntimeError("zavřené DM")
        self.dms.append(kwargs.get("embed") or args)


class FakeBot:
    def __init__(self, guild: FakeGuild, users: dict[int, FakeUser]):
        self._guild = guild
        self._users = users

    def get_guild(self, gid):
        return self._guild

    def get_user(self, uid):
        return self._users.get(int(uid))

    async def fetch_user(self, uid):
        u = self._users.get(int(uid))
        if u is None:
            raise RuntimeError("uživatel neexistuje")
        return u


class FakeResponse:
    def __init__(self):
        self.deferred = False
        self.messages: list[str] = []

    async def defer(self, ephemeral=False):
        self.deferred = True

    async def send_message(self, content=None, **kwargs):
        self.messages.append(content or "")

    def is_done(self):
        return self.deferred


class FakeFollowup:
    def __init__(self):
        self.messages: list[str] = []

    async def send(self, content=None, **kwargs):
        self.messages.append(content or "")


class FakeInteraction:
    def __init__(self, user: FakeMember, guild: FakeGuild | None = None):
        self.user = user
        self.guild = guild
        self.response = FakeResponse()
        self.followup = FakeFollowup()

    @property
    def replies(self) -> list[str]:
        return self.response.messages + self.followup.messages


class FakeConfig:
    guild_id = 631124326522945546
    student_role_id = 100
    teacher_role_id = 101
    admin_role_id = 200
    moderator_role_id = 0  # as in the production .env
    host_role_id = 201
    absolvent_role_id = 202
    vip_role_id = 0  # as in the production .env
    verification_channel_id = 300


class FakeConn:
    """Swallows SQL and records it. It does not verify the SQL itself — that is
    what the integration tests against a real Postgres are for."""

    def __init__(self, log: list[str]):
        self._log = log

    async def execute(self, sql, *args):
        self._log.append(sql.strip().splitlines()[0][:60])

    async def fetch(self, sql, *args):
        return []

    async def fetchrow(self, sql, *args):
        return None

    async def fetchval(self, sql, *args):
        return 0


class _Acquire:
    def __init__(self, log):
        self._log = log

    async def __aenter__(self):
        return FakeConn(self._log)

    async def __aexit__(self, *a):
        return False


class FakePool:
    """Minimal asyncpg pool stand-in so the whole handler path runs through."""

    def __init__(self):
        self.sql: list[str] = []

    def acquire(self, *a, **kw):
        return _Acquire(self.sql)


class RecordingLogger:
    """Captures the admin log so tests can assert what was reported where."""

    def __init__(self):
        self.entries: list[tuple[str, str]] = []

    async def log_custom(self, service=None, title="", description="", level=None, fields=None):
        self.entries.append((title, description))

    async def log_error(self, service=None, error=None, context=None):
        self.entries.append(("ERROR", str(error)))

    def titles(self) -> str:
        return " | ".join(t for t, _ in self.entries)


@pytest.fixture(autouse=True)
def _bez_cekani(monkeypatch):
    """Zero the delay between DMs.

    In production it is 1.2 s because of Discord rate limits (0.5 s produced 112
    429 errors in a week), but in a test it is just waiting — nine tests would take
    over seven seconds and nobody would run them.
    """
    import bot.cogs.auth_management_cog as mod

    monkeypatch.setattr(mod, "DM_DELAY_S", 0.0)


# --------------------------------------------------------------------------- #
# Building the cog without the constructor (it starts loops)
# --------------------------------------------------------------------------- #


def build_cog(members: dict[int, FakeMember], users: dict[int, FakeUser], **state):
    guild = FakeGuild(members, roles={100: FakeRole(100, "Student"), 101: FakeRole(101, "Teacher")})
    for m in members.values():
        m.guild = guild
    cog = AuthManagementCog.__new__(AuthManagementCog)
    cog.bot = FakeBot(guild, users)
    cog.config = FakeConfig()
    cog.db_pool = FakePool()  # writes are swallowed, the flow runs through
    cog.embed_logger = RecordingLogger()
    cog.campaign = "2026-08"
    cog.purge_in_progress = state.get("in_progress", True)
    cog.purge_queue = list(state.get("queue", []))
    cog.wave_index = state.get("wave_index", 0)
    cog.wave_remaining = state.get("wave_remaining", 0)
    cog.wave_started_at = state.get("wave_started_at")
    cog.paused = state.get("paused", False)
    cog._schema_ready = True
    cog.load_config()
    return cog, guild


def student(mid: int) -> FakeMember:
    return FakeMember(mid, roles=[FakeRole(100, "Student"), FakeRole(500, "FEI")])


# --------------------------------------------------------------------------- #
# /auth campaign — the brake must actually brake
# --------------------------------------------------------------------------- #


def test_pozastaveni_zastavi_i_rozpracovanou_davku():
    """Regression: `pozastavit` must also stop people inside the batch in progress.

    `batch` is a local list and the loop contains `await`, so the slash command
    runs between two users. Previously it was checked only before the batch — the
    admin got "nikomu dalšímu se nic neodebere" and the remaining up to 100 people
    lost their verification anyway. Exactly what the checkpoint was meant to prevent.
    """
    ids = list(range(1000, 1010))
    members = {i: student(i) for i in ids}
    users = {i: FakeUser(i) for i in ids}
    cog, _ = build_cog(members, users, queue=ids, wave_remaining=10)

    async def scenar():
        # After the third processed person the admin pauses the campaign.
        original = cog.notify_user
        zpracovano = {"n": 0}

        async def notify_a_pak_pauza(uid, embed, campaign=None):
            zpracovano["n"] += 1
            if zpracovano["n"] == 3:
                cog.paused = True
            return await original(uid, embed, campaign=campaign)

        cog.notify_user = notify_a_pak_pauza
        await cog.purge_processor()
        return zpracovano["n"]

    zpracovano = asyncio.run(scenar())

    odebrano = [m for m in members.values() if m.removed]
    assert zpracovano == 3, "smyčka měla po pauze skončit"
    assert len(odebrano) == 3, f"po pauze se sáhlo na {len(odebrano)} lidí místo 3"
    # Unprocessed people must go back to the queue, not disappear.
    assert len(cog.purge_queue) == 7, f"ve frontě zbylo {len(cog.purge_queue)} místo 7"


def test_ukonceni_nespusti_verejne_zminky():
    """Regression: `ukoncit` empties the queue — and that must not be treated as
    a proper completion of the campaign.

    Previously an empty queue meant "done": the admin log got "Re-verifikace
    dokončena" right next to "ukončena", and above all `announce_unreachable` ran,
    i.e. public mentions of people in the verification channel — at the moment the
    admin wanted to quietly stop the campaign over a suspected problem.
    """
    ids = list(range(2000, 2005))
    members = {i: student(i) for i in ids}
    users = {i: FakeUser(i) for i in ids}
    cog, _ = build_cog(members, users, queue=ids, wave_remaining=5)

    volano = {"announce": 0}

    async def spy_announce():
        volano["announce"] += 1
        return 0

    cog.announce_unreachable = spy_announce

    async def scenar():
        original = cog.notify_user

        async def notify_a_pak_stop(uid, embed, campaign=None):
            # The admin ends the campaign in the middle of a batch.
            cog.purge_in_progress = False
            cog.purge_queue = []
            return await original(uid, embed, campaign=campaign)

        cog.notify_user = notify_a_pak_stop
        await cog.purge_processor()

    asyncio.run(scenar())

    assert volano["announce"] == 0, "ukončení kampaně nesmí pingnout lidi v kanálu"
    assert "dokončena" not in cog.embed_logger.titles().lower()


# --------------------------------------------------------------------------- #
# Scope of the change
# --------------------------------------------------------------------------- #


def test_odebere_se_jen_studentska_role():
    """Faculty, year and game roles stay — that is the core of the August fix."""
    m = FakeMember(
        3000,
        roles=[FakeRole(100, "Student"), FakeRole(500, "FEI"), FakeRole(501, "18+")],
    )
    cog, _ = build_cog({3000: m}, {3000: FakeUser(3000)}, queue=[3000], wave_remaining=1)

    asyncio.run(cog.purge_processor())

    zbyle = {r.name for r in m.roles}
    assert zbyle == {"FEI", "18+"}, f"zůstalo {zbyle}"
    assert [r.name for r in m.removed] == ["Student"]


def test_staff_se_neodoveri():
    """A moderator without a configured role and an admin must pass the queue unharmed."""
    mod = FakeMember(4000, roles=[FakeRole(100, "Student")], perms=FakePerms(ban_members=True))
    admin = FakeMember(4001, roles=[FakeRole(100, "Student")], perms=FakePerms(administrator=True))
    bezny = student(4002)
    members = {4000: mod, 4001: admin, 4002: bezny}
    users = {i: FakeUser(i) for i in members}
    cog, _ = build_cog(members, users, queue=list(members), wave_remaining=3)

    asyncio.run(cog.purge_processor())

    assert mod.removed == [], "moderátor přišel o roli"
    assert admin.removed == [], "admin přišel o roli"
    assert [r.name for r in bezny.removed] == ["Student"], "běžný člen měl být odbaven"


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #


def test_nedorucitelny_dostane_zaznam_a_ne_mizejici_ping():
    """When a DM fails, it must not pretend to be delivered.

    The August version pinged the person in the channel and deleted the message
    after 5 s — so 1,123 people effectively got nothing, and no trace remained.
    """
    m = student(5000)
    u = FakeUser(5000, fail=True)
    cog, _ = build_cog({5000: m}, {5000: u}, queue=[5000], wave_remaining=1)

    vysledek = asyncio.run(cog.notify_user(5000, embed=None))

    assert vysledek == "unreachable"
    assert u.dms == []


def test_dm_se_doruci_a_ohlasi():
    m = student(5001)
    u = FakeUser(5001)
    cog, _ = build_cog({5001: m}, {5001: u}, queue=[5001], wave_remaining=1)

    vysledek = asyncio.run(cog.notify_user(5001, embed=None))

    assert vysledek == "dm"
    assert len(u.dms) == 1


# --------------------------------------------------------------------------- #
# Safeguard against bad configuration
# --------------------------------------------------------------------------- #


def test_davka_bez_jedineho_odebrani_kampan_pozastavi():
    """When nothing is removed from anyone, it is almost certainly a wrong role ID.

    Without this brake the campaign would silently run through the whole queue
    "with nothing to do" and nobody would notice that nothing happened — or worse,
    that something other than intended was happening.
    """
    # Nobody has the student role → nothing to remove.
    members = {i: FakeMember(i, roles=[FakeRole(500, "FEI")]) for i in range(6000, 6005)}
    users = {i: FakeUser(i) for i in members}
    cog, _ = build_cog(members, users, queue=list(members), wave_remaining=5)

    asyncio.run(cog.purge_processor())

    assert cog.paused is True, "kampaň měla zastavit"
    assert "POZASTAVENA" in cog.embed_logger.titles()


# --------------------------------------------------------------------------- #
# Restoring roles
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("exclude_sso,ocekavane", [(False, {"Student"}), (True, set())])
def test_host_absolvent_nedostane_studentskou_roli(exclude_sso, ocekavane):
    """Whoever picks Host/Absolvent gets their roles back — but not the student one."""
    m = FakeMember(7000, roles=[])
    cog, guild = build_cog({7000: m}, {7000: FakeUser(7000)})

    async def fake_pending(pool, uid):
        return [100]  # student role only

    async def fake_mark(pool, uid, via):
        return None

    import bot.cogs.auth_management_cog as mod

    puvodni_pending = mod.ReverificationQueries.get_pending
    puvodni_mark = mod.ReverificationQueries.mark_restored
    mod.ReverificationQueries.get_pending = fake_pending
    mod.ReverificationQueries.mark_restored = fake_mark
    try:
        vraceno = asyncio.run(cog.restore_user_roles(m, via="claim", exclude_sso=exclude_sso))
    finally:
        mod.ReverificationQueries.get_pending = puvodni_pending
        mod.ReverificationQueries.mark_restored = puvodni_mark

    assert set(vraceno) == ocekavane
