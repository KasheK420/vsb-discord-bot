"""/gamble wallet is an alias of /gamble balance; both must answer the same."""

import asyncio
from types import SimpleNamespace

import pytest

import bot.cogs.gambling_cog as gc
from bot.cogs.gambling_cog import GamblingCog


class _Response:
    def __init__(self):
        self.deferred = False
        self.sent = []

    async def defer(self, ephemeral=False):
        self.deferred = True

    async def send_message(self, content, ephemeral=False):
        self.sent.append(content)


class _Followup:
    def __init__(self):
        self.sent = []

    async def send(self, content, ephemeral=False):
        self.sent.append(content)


def _itx(channel_id=5):
    return SimpleNamespace(
        user=SimpleNamespace(id=42),
        channel_id=channel_id,
        response=_Response(),
        followup=_Followup(),
    )


def _cog(channel_id=0):
    cog = GamblingCog.__new__(GamblingCog)
    cog.channel_id = channel_id
    return cog


@pytest.mark.parametrize("command", ["gamble_balance", "gamble_wallet"])
def test_balance_and_wallet_report_points(monkeypatch, command):
    async def _points(user_id):
        assert user_id == 42
        return 123

    monkeypatch.setattr(gc, "get_points", _points)
    itx = _itx()
    asyncio.run(getattr(GamblingCog, command).callback(_cog(), itx))
    assert itx.response.deferred is True
    assert itx.followup.sent and "123" in itx.followup.sent[-1]


def test_wallet_respects_gambling_channel(monkeypatch):
    async def _points(user_id):  # pragma: no cover - must not be reached
        raise AssertionError("points must not be read outside the gambling channel")

    monkeypatch.setattr(gc, "get_points", _points)
    itx = _itx(channel_id=5)
    asyncio.run(GamblingCog.gamble_wallet.callback(_cog(channel_id=9), itx))
    assert itx.response.sent and "gambling" in itx.response.sent[-1]


def test_wallet_and_balance_are_registered():
    names = {c.name for c in GamblingCog.group.commands}
    assert {"balance", "wallet"} <= names
