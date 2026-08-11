from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import bot.cogs.daily18_cog as modul
from bot.cogs.daily18_cog import Daily18Cog, Krmivo
from bot.database.queries.daily18_queries import Daily18Queries
from bot.utils.daily18_facts import DailyFact
from bot.utils.daily18_redgifs import REDGIFS_POLICIES, RedgifsMedia, SelectionDiagnostics

KANAL = 878010659424583711
HOLKA = Krmivo("holka", KANAL, "redgifs", "Holka dne")
KLUCI_KANAL = KANAL + 1
KLUK = Krmivo("kluk", KLUCI_KANAL, "redgifs", "Kluk dne")
ANIME = Krmivo("anime", KANAL, "anime", "Anime")


class ConcurrencyTracker:
    def __init__(self):
        self.active = 0
        self.max_active = 0

    async def enter(self):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1


class _FakeKanal:
    def __init__(
        self,
        nsfw: bool,
        *,
        channel_id: int = KANAL,
        message_id: int = 1,
        send_error: Exception | None = None,
        tracker: ConcurrencyTracker | None = None,
        filesize_limit: int = 8 * 1024 * 1024,
        nsfw_sequence: list[bool] | None = None,
        events: list[str] | None = None,
    ):
        self.id = channel_id
        self.name = "daily18"
        self.guild = SimpleNamespace(filesize_limit=filesize_limit)
        self._nsfw = nsfw
        self._nsfw_sequence = list(nsfw_sequence or [])
        self.message_id = message_id
        self.send_error = send_error
        self.tracker = tracker
        self.events = events
        self.poslano: list[dict] = []

    def is_nsfw(self) -> bool:
        if self._nsfw_sequence:
            return self._nsfw_sequence.pop(0)
        return self._nsfw

    async def send(self, **kwargs):
        if self.events is not None:
            self.events.append("send")
        if self.tracker is not None:
            await self.tracker.enter()
        if self.send_error is not None:
            raise self.send_error
        self.poslano.append(kwargs)
        return SimpleNamespace(id=self.message_id)


class _FakeBot:
    def __init__(self, channels):
        self.channels = channels if isinstance(channels, dict) else {channels.id: channels}
        self.embed_logger = None

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)


def _cog(channel_or_channels):
    return Daily18Cog(_FakeBot(channel_or_channels))


@pytest.fixture(autouse=True)
def _bez_discordu(monkeypatch):
    monkeypatch.setattr(modul.discord, "TextChannel", _FakeKanal)


def _media() -> RedgifsMedia:
    return RedgifsMedia(
        id="Abc123",
        video="https://media.redgifs.com/Abc123.mp4",
        video_sd="https://media.redgifs.com/Abc123-mobile.mp4",
        poster="https://media.redgifs.com/Abc123-poster.jpg",
        author="verified_creator",
        page_url="https://www.redgifs.com/watch/Abc123",
        query="Solo Female",
        tags=("female", "solo"),
        key="redgifs:Abc123",
        quality=6,
        duration_seconds=12,
    )


def _fact() -> DailyFact:
    return DailyFact(
        key="wikimedia:fact123",
        year=1999,
        text="Astronomove pozorovali zatmeni Slunce.",
        source_url="https://cs.wikipedia.org/wiki/Zatmeni_Slunce",
        score=2,
    )


def _prepared_redgifs(*_args, **_kwargs):
    async def result():
        return modul.PreparedDailyPost(
            media_key="redgifs:Abc123",
            fact=None,
            diagnostics=SelectionDiagnostics(selected_id="Abc123"),
            redgifs=_media(),
        )

    return result()


def _prepared_redgifs_with_fact(*_args, **_kwargs):
    async def result():
        return modul.PreparedDailyPost(
            media_key="redgifs:Abc123",
            fact=_fact(),
            diagnostics=SelectionDiagnostics(selected_id="Abc123"),
            redgifs=_media(),
        )

    return result()


def _db(monkeypatch, *, events=None, commit=None):
    conn = object()
    pool = object()
    monkeypatch.setattr(modul.database_service, "pool", pool)

    @asynccontextmanager
    async def post_lock(actual_pool):
        assert actual_pool is pool
        if events is not None:
            events.append("advisory_acquire")
        try:
            yield conn
        finally:
            if events is not None:
                events.append("advisory_release")

    async def seen(_conn, prefix):
        assert _conn is conn
        if events is not None:
            events.append(f"seen:{prefix}")
        return set()

    async def seen_feed(_conn, feed):
        assert _conn is conn
        if events is not None:
            events.append(f"seen-feed:{feed}")
        return set()

    async def order(_conn, feed):
        assert _conn is conn
        if events is not None:
            events.append(f"order:{feed}")
        return 7

    commit_mock = commit or AsyncMock(return_value=True)
    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(post_lock))
    monkeypatch.setattr(Daily18Queries, "videne_globalne", staticmethod(seen))
    monkeypatch.setattr(Daily18Queries, "videne_pro_feed", staticmethod(seen_feed))
    monkeypatch.setattr(Daily18Queries, "nahled_poradi", staticmethod(order))
    monkeypatch.setattr(Daily18Queries, "zapis_uspesny_post", commit_mock)
    return conn, commit_mock


@pytest.mark.asyncio
async def test_do_kanalu_bez_18_se_neposila():
    channel = _FakeKanal(nsfw=False)
    assert await _cog(channel)._overeny_kanal(KANAL) is None
    assert channel.poslano == []


@pytest.mark.asyncio
async def test_do_kanalu_s_18_se_posilat_smi():
    channel = _FakeKanal(nsfw=True)
    assert await _cog(channel)._overeny_kanal(KANAL) is channel


@pytest.mark.asyncio
async def test_send_failure_nezvysi_poradi_ani_neulozi_seen(monkeypatch):
    response = SimpleNamespace(status=500, reason="test failure")
    channel = _FakeKanal(
        nsfw=True,
        send_error=discord.HTTPException(response, "test failure"),
    )
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    _, commit = _db(monkeypatch)

    result = await cog.posli(HOLKA)

    assert "odeslání selhalo" in result
    commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_uspesny_send_commitne_message_id_media_a_fakt(monkeypatch):
    channel = _FakeKanal(nsfw=True, message_id=777)
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs_with_fact)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    conn, commit = _db(monkeypatch)

    assert await cog.posli(HOLKA) == "odesláno"
    assert commit.await_args.args == (conn,)
    assert commit.await_args.kwargs["message_id"] == 777
    assert commit.await_args.kwargs["media_key"] == "redgifs:Abc123"
    assert commit.await_args.kwargs["fact_key"].startswith("wikimedia:")


@pytest.mark.asyncio
async def test_dva_soubezne_posty_stejneho_feedu_serializuje_lock(monkeypatch):
    tracker = ConcurrencyTracker()
    cog = _cog(_FakeKanal(nsfw=True, tracker=tracker))
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    _db(monkeypatch)

    await asyncio.gather(cog.posli(HOLKA), cog.posli(HOLKA))

    assert tracker.max_active == 1


@pytest.mark.asyncio
async def test_dva_soubezne_posty_ruzneho_feedu_serializuje_globalni_lock(monkeypatch):
    tracker = ConcurrencyTracker()
    channels = {
        KANAL: _FakeKanal(nsfw=True, channel_id=KANAL, tracker=tracker),
        KLUCI_KANAL: _FakeKanal(nsfw=True, channel_id=KLUCI_KANAL, tracker=tracker),
    }
    cog = _cog(channels)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    _db(monkeypatch)

    await asyncio.gather(cog.posli(HOLKA), cog.posli(KLUK))

    assert tracker.max_active == 1


@pytest.mark.asyncio
async def test_anime_stale_pouziva_puvodni_booru_cestu():
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service.anime_obrazek = AsyncMock(
        return_value={
            "klic": "danbooru:1",
            "soubor": "https://cdn.donmai.us/a.jpg",
            "zdroj": "danbooru",
            "id": 1,
            "odkaz": "https://danbooru.donmai.us/posts/1",
        }
    )
    cog.service.fakt = AsyncMock(return_value=None)
    cog.service.redgifs_video = AsyncMock()

    prepared = await cog._priprav(ANIME, set(), set())

    assert prepared.media_key == "danbooru:1"
    cog.service.anime_obrazek.assert_awaited_once_with(set())
    cog.service.redgifs_video.assert_not_awaited()


@pytest.mark.asyncio
async def test_priprava_a_dekorace_jsou_bez_db_a_discord_side_effectu():
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    cog.service.redgifs_video = AsyncMock(
        return_value=(_media(), SelectionDiagnostics(selected_id="Abc123"))
    )
    cog.service.fakt = AsyncMock(return_value=_fact())
    cog.service.stahni_redgifs = AsyncMock(return_value=None)

    prepared = await cog._priprav(HOLKA, set(), set())
    payload = await cog._ozdob(prepared, HOLKA, 7, 8 * 1024 * 1024)

    assert channel.poslano == []
    assert payload["embed"].title == "Holka dne #7"
    assert payload["embed"].image.url == _media().poster


@pytest.mark.asyncio
async def test_uspesny_gif_je_priloha_uvnitr_embedu():
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service.stahni_redgifs = AsyncMock(return_value=b"mp4")
    cog.service.video_na_gif = AsyncMock(return_value=b"GIF89a")
    prepared = modul.PreparedDailyPost(
        media_key=_media().key,
        fact=None,
        diagnostics=SelectionDiagnostics(selected_id="Abc123"),
        redgifs=_media(),
    )

    payload = await cog._ozdob(prepared, HOLKA, 7, 8 * 1024 * 1024)

    assert payload["embed"].image.url == "attachment://holka.gif"
    assert payload["file"].filename == "holka.gif"
    cog.service.video_na_gif.assert_awaited_once_with(b"mp4", max_output_bytes=8 * 1024 * 1024)


@pytest.mark.asyncio
async def test_nsfw_se_kontroluje_znovu_tesne_pred_sendem(monkeypatch):
    channel = _FakeKanal(nsfw=True, nsfw_sequence=[True, False])
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    _, commit = _db(monkeypatch)

    result = await cog.posli(HOLKA)

    assert "18+" in result
    assert channel.poslano == []
    commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_posli_pouzit_live_guild_filesize_limit(monkeypatch):
    channel = _FakeKanal(nsfw=True, filesize_limit=25_000_000)
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    decorate = AsyncMock(return_value={"embed": discord.Embed()})
    monkeypatch.setattr(cog, "_ozdob", decorate)
    _db(monkeypatch)

    assert await cog.posli(HOLKA) == "odesláno"
    assert decorate.await_args.args[3] == 25_000_000


@pytest.mark.asyncio
async def test_advisory_lock_obali_selection_send_i_commit(monkeypatch):
    events: list[str] = []
    channel = _FakeKanal(nsfw=True, events=events)
    cog = _cog(channel)

    async def prepare(*_args):
        events.append("prepare")
        return await _prepared_redgifs()

    async def commit(*_args, **_kwargs):
        events.append("commit")
        return True

    monkeypatch.setattr(cog, "_priprav", prepare)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    _db(monkeypatch, events=events, commit=AsyncMock(side_effect=commit))

    assert await cog.posli(HOLKA) == "odesláno"
    assert events[0] == "advisory_acquire"
    assert events.index("prepare") < events.index("send") < events.index("commit")
    assert events[-1] == "advisory_release"


@pytest.mark.asyncio
async def test_post_send_commit_failure_zablokuje_feed_a_ohlasi_message_id(monkeypatch):
    channel = _FakeKanal(nsfw=True, message_id=777)
    cog = _cog(channel)
    cog.embed_logger = SimpleNamespace(log_custom=AsyncMock())
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    commit = AsyncMock(side_effect=RuntimeError("dedup conflict"))
    _db(monkeypatch, commit=commit)

    first = await cog.posli(HOLKA)
    second = await cog.posli(HOLKA)

    assert "odesláno, ale DB commit selhal" in first
    assert "zablokovan" in second
    assert len(channel.poslano) == 1
    assert cog.embed_logger.log_custom.await_args.kwargs["level"] is modul.LogLevel.CRITICAL
    assert "777" in cog.embed_logger.log_custom.await_args.kwargs["description"]


@pytest.mark.asyncio
async def test_bez_db_poolu_se_nepripravuje_ani_neposila(monkeypatch):
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    prepare = AsyncMock()
    monkeypatch.setattr(cog, "_priprav", prepare)
    monkeypatch.setattr(modul.database_service, "pool", None)

    result = await cog.posli(HOLKA)

    assert "databáze" in result
    prepare.assert_not_awaited()
    assert channel.poslano == []


def test_redgifs_feed_pouzivaji_pevne_politiky():
    assert {feed.klic for feed in modul._krmiva() if feed.druh == "redgifs"} == set(
        REDGIFS_POLICIES
    )
    assert "Funny Porn" in {rule.query for rule in REDGIFS_POLICIES["sranda"].rules}
