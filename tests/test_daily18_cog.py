from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date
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
        send_started: asyncio.Event | None = None,
        send_release: asyncio.Event | None = None,
        send_cancelled: bool = False,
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
        self.send_started = send_started
        self.send_release = send_release
        self.send_cancelled = send_cancelled
        self.poslano: list[dict] = []

    def is_nsfw(self) -> bool:
        if self._nsfw_sequence:
            return self._nsfw_sequence.pop(0)
        return self._nsfw

    async def send(self, **kwargs):
        if self.events is not None:
            self.events.append("send")
        if self.send_started is not None:
            self.send_started.set()
        if self.send_release is not None:
            await self.send_release.wait()
        if self.send_cancelled:
            raise asyncio.CancelledError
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

    async def state(_conn, feed):
        assert _conn is conn
        if events is not None:
            events.append(f"state:{feed}")
        return None, False

    commit_mock = commit or AsyncMock(return_value=True)
    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(post_lock))
    monkeypatch.setattr(Daily18Queries, "videne_globalne", staticmethod(seen))
    monkeypatch.setattr(Daily18Queries, "videne_pro_feed", staticmethod(seen_feed))
    monkeypatch.setattr(Daily18Queries, "nahled_poradi", staticmethod(order))
    monkeypatch.setattr(Daily18Queries, "stav_na_conn", staticmethod(state), raising=False)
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
async def test_dve_instance_po_stale_prechecku_poslou_automaticky_jen_jednou(monkeypatch):
    pool = object()
    conn = object()
    advisory_lock = asyncio.Lock()
    shared = {"last_posted": date(2000, 1, 1), "paused": False, "poradi": 0}
    channels = [_FakeKanal(nsfw=True), _FakeKanal(nsfw=True)]
    cogs = [_cog(channel) for channel in channels]
    for cog in cogs:
        monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
        monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    monkeypatch.setattr(modul.database_service, "pool", pool)

    @asynccontextmanager
    async def post_lock(actual_pool):
        assert actual_pool is pool
        async with advisory_lock:
            yield conn

    async def stale_state(_pool, _feed):
        return date(2000, 1, 1), False

    async def locked_state(actual_conn, _feed):
        assert actual_conn is conn
        return shared["last_posted"], shared["paused"]

    async def seen(*_args):
        return set()

    async def order(*_args):
        return shared["poradi"] + 1

    async def commit(*_args, **kwargs):
        shared["last_posted"] = kwargs["den"]
        shared["poradi"] = kwargs["poradi"]
        return True

    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(post_lock))
    monkeypatch.setattr(Daily18Queries, "stav", staticmethod(stale_state))
    monkeypatch.setattr(Daily18Queries, "stav_na_conn", staticmethod(locked_state), raising=False)
    monkeypatch.setattr(Daily18Queries, "videne_globalne", staticmethod(seen))
    monkeypatch.setattr(Daily18Queries, "nahled_poradi", staticmethod(order))
    monkeypatch.setattr(Daily18Queries, "zapis_uspesny_post", staticmethod(commit))

    stale = await asyncio.gather(
        Daily18Queries.stav(pool, "holka"),
        Daily18Queries.stav(pool, "holka"),
    )
    assert stale == [(date(2000, 1, 1), False), (date(2000, 1, 1), False)]

    results = await asyncio.gather(*(cog.posli(HOLKA) for cog in cogs))

    assert results.count("odesláno") == 1
    assert sum(len(channel.poslano) for channel in channels) == 1


def _assert_lifecycle_locks_released(cog, events):
    assert not cog._feed_locks["holka"].locked()
    assert not cog._global_post_lock.locked()
    assert events[-1] == "advisory_release"


@pytest.mark.asyncio
async def test_cancel_behem_pripravy_neodesle_a_uvolni_vsechny_zamky(monkeypatch):
    events: list[str] = []
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    prepare_started = asyncio.Event()

    async def prepare(*_args):
        prepare_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(cog, "_priprav", prepare)
    _conn, commit = _db(monkeypatch, events=events)
    task = asyncio.create_task(cog.posli(HOLKA))
    await prepare_started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert channel.poslano == []
    commit.assert_not_awaited()
    assert "holka" not in cog._commit_blocked
    _assert_lifecycle_locks_released(cog, events)


@pytest.mark.asyncio
async def test_cancel_behem_send_dokonci_send_i_commit_a_pak_se_propaguje(monkeypatch):
    events: list[str] = []
    send_started = asyncio.Event()
    send_release = asyncio.Event()
    channel = _FakeKanal(
        nsfw=True,
        message_id=777,
        events=events,
        send_started=send_started,
        send_release=send_release,
    )
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    _conn, commit = _db(monkeypatch, events=events)
    task = asyncio.create_task(cog.posli(HOLKA))
    await send_started.wait()

    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    send_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    commit.assert_awaited_once()
    assert len(channel.poslano) == 1
    assert "holka" not in cog._commit_blocked
    _assert_lifecycle_locks_released(cog, events)


@pytest.mark.asyncio
async def test_cancel_behem_commitu_dokonci_commit_a_pak_se_propaguje(monkeypatch):
    events: list[str] = []
    commit_started = asyncio.Event()
    commit_release = asyncio.Event()
    committed = False
    channel = _FakeKanal(nsfw=True, message_id=778, events=events)
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))

    async def commit(*_args, **_kwargs):
        nonlocal committed
        events.append("commit_started")
        commit_started.set()
        await commit_release.wait()
        committed = True
        events.append("commit_done")
        return True

    _db(monkeypatch, events=events, commit=AsyncMock(side_effect=commit))
    task = asyncio.create_task(cog.posli(HOLKA))
    await commit_started.wait()

    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    commit_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert committed is True
    assert "holka" not in cog._commit_blocked
    _assert_lifecycle_locks_released(cog, events)


@pytest.mark.asyncio
async def test_neurcity_cancelled_send_fail_closed_zablokuje_feed(monkeypatch):
    events: list[str] = []
    channel = _FakeKanal(nsfw=True, send_cancelled=True)
    cog = _cog(channel)
    cog.embed_logger = SimpleNamespace(log_custom=AsyncMock())
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    _conn, commit = _db(monkeypatch, events=events)

    with pytest.raises(asyncio.CancelledError):
        await cog.posli(HOLKA)

    commit.assert_not_awaited()
    assert "holka" in cog._commit_blocked
    assert cog.embed_logger.log_custom.await_args.kwargs["level"] is modul.LogLevel.CRITICAL
    _assert_lifecycle_locks_released(cog, events)


@pytest.mark.asyncio
async def test_cog_unload_pocka_az_posli_uvolni_vsechny_zamky(monkeypatch):
    events: list[str] = []
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service.close = AsyncMock()
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    conn, commit = _db(monkeypatch, events=events)
    advisory_exit_started = asyncio.Event()
    advisory_exit_release = asyncio.Event()

    @asynccontextmanager
    async def delayed_post_lock(_pool):
        events.append("advisory_acquire")
        try:
            yield conn
        finally:
            advisory_exit_started.set()
            await advisory_exit_release.wait()
            events.append("advisory_release")

    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(delayed_post_lock))
    posting = asyncio.create_task(cog.posli(HOLKA, rucne=True))
    await advisory_exit_started.wait()
    commit.assert_awaited_once()
    unload = asyncio.create_task(cog.cog_unload())
    await asyncio.sleep(0)

    close_called_early = cog.service.close.await_count
    unload_finished_early = unload.done()
    feed_was_locked = cog._feed_locks["holka"].locked()
    global_was_locked = cog._global_post_lock.locked()
    advisory_exit_release.set()
    await asyncio.gather(posting, unload)

    assert close_called_early == 0
    assert unload_finished_early is False
    assert feed_was_locked is True
    assert global_was_locked is True
    _assert_lifecycle_locks_released(cog, events)
    cog.service.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_blokovany_critical_log_bezi_az_po_uvolneni_vsech_zamku(monkeypatch):
    events: list[str] = []
    logger_started = asyncio.Event()
    logger_release = asyncio.Event()
    cog = _cog(_FakeKanal(nsfw=True, message_id=779))
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))

    async def blocked_log(**_kwargs):
        logger_started.set()
        await logger_release.wait()

    cog.embed_logger = SimpleNamespace(log_custom=AsyncMock(side_effect=blocked_log))
    _db(monkeypatch, events=events, commit=AsyncMock(side_effect=RuntimeError("commit")))
    posting = asyncio.create_task(cog.posli(HOLKA, rucne=True))
    await logger_started.wait()
    await asyncio.sleep(0)

    events_while_logger_blocked = list(events)
    feed_locked_while_logger_blocked = cog._feed_locks["holka"].locked()
    global_locked_while_logger_blocked = cog._global_post_lock.locked()
    logger_release.set()
    result = await posting

    assert "advisory_release" in events_while_logger_blocked
    assert feed_locked_while_logger_blocked is False
    assert global_locked_while_logger_blocked is False
    assert "holka" in cog._commit_blocked
    assert result == "odesláno, ale DB commit selhal; feed je zablokovaný"


@pytest.mark.asyncio
async def test_zaseknuty_critical_log_ma_kratky_timeout(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True, message_id=780))
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    monkeypatch.setattr(modul, "CRITICAL_LOG_TIMEOUT_S", 0.01, raising=False)
    logger_started = asyncio.Event()
    logger_release = asyncio.Event()

    async def stuck_log(**_kwargs):
        logger_started.set()
        await logger_release.wait()

    cog.embed_logger = SimpleNamespace(log_custom=AsyncMock(side_effect=stuck_log))
    _db(monkeypatch, commit=AsyncMock(side_effect=RuntimeError("commit")))
    posting = asyncio.create_task(cog.posli(HOLKA, rucne=True))
    await logger_started.wait()
    await asyncio.sleep(0.05)

    finished_before_release = posting.done()
    logger_release.set()
    result = await posting

    assert finished_before_release is True
    assert result == "odesláno, ale DB commit selhal; feed je zablokovaný"
    assert not cog._feed_locks["holka"].locked()
    assert not cog._global_post_lock.locked()


@pytest.mark.asyncio
async def test_cancel_se_propaguje_i_kdyz_lifecycle_soucasne_dobehne(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True))
    lifecycle = asyncio.create_task(asyncio.sleep(0, result="odesláno"))
    await lifecycle

    async def cancelled_shield(_lifecycle):
        raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "shield", cancelled_shield)

    with pytest.raises(asyncio.CancelledError):
        await cog._pockej_na_chraneny_lifecycle(lifecycle)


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
