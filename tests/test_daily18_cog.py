from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord import app_commands

import bot.cogs.daily18_cog as modul
from bot.cogs.daily18_cog import Daily18Cog, Krmivo, format_diagnostics
from bot.database.queries.daily18_queries import Daily18Queries
from bot.utils.daily18_components import VOTE_DOWN_CUSTOM_ID, VOTE_UP_CUSTOM_ID, Daily18RatingView
from bot.utils.daily18_facts import DailyFact
from bot.utils.daily18_rating import Daily18Post, LearningProfile, VoteSummary
from bot.utils.daily18_redgifs import REDGIFS_POLICIES, RedgifsMedia, SelectionDiagnostics
from bot.utils.daily18_submissions import (
    QueueSource,
    SubmissionCreateResult,
    SubmissionCreateStatus,
    SubmissionRecord,
    SubmissionRetentionResult,
    SubmissionSource,
    SubmissionStatus,
    SubmissionValidation,
    ValidatedSubmission,
)

KANAL = 878010659424583711
HOLKA = Krmivo("holka", KANAL, "redgifs", "Holka dne")
KOCKA_KANAL = KANAL + 1
KOCKOHOLKA = Krmivo("anime", KOCKA_KANAL, "anime", "Kočkoholka dne")
ZRUSENY_KLUK = Krmivo("kluk", KOCKA_KANAL, "redgifs", "Kluk dne")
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
        self.guild = SimpleNamespace(id=1234, filesize_limit=filesize_limit)
        self.guild.get_member = lambda user_id: SimpleNamespace(
            id=user_id, guild_permissions=SimpleNamespace(manage_guild=True)
        )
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
        self.added_views = []

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def add_view(self, view):
        self.added_views.append(view)


class _FakeInteractionResponse:
    def __init__(self, interaction):
        self.interaction = interaction

    async def defer(self, *, ephemeral=False):
        self.interaction.deferred_ephemeral = ephemeral

    async def send_message(self, content=None, *, embed=None, ephemeral=False, **_kwargs):
        self.interaction._record(content=content, embed=embed, ephemeral=ephemeral)


class _FakeInteractionFollowup:
    def __init__(self, interaction):
        self.interaction = interaction

    async def send(self, content=None, *, embed=None, ephemeral=False, **kwargs):
        self.interaction.followup_kwargs.append(kwargs)
        self.interaction._record(content=content, embed=embed, ephemeral=ephemeral)


class _FakeInteraction:
    def __init__(self, *, channel_id: int, guild_id: int | None = 1234, user_id: int = 5678):
        self.channel_id = channel_id
        self.guild_id = guild_id
        self.user = SimpleNamespace(id=user_id, bot=False)
        self.permissions = SimpleNamespace(manage_guild=True)
        self.response = _FakeInteractionResponse(self)
        self.followup = _FakeInteractionFollowup(self)
        self.deferred_ephemeral = False
        self.last_ephemeral = None
        self.last_embed = None
        self.followup_kwargs: list[dict] = []

    def _record(self, *, content, embed, ephemeral):
        assert ephemeral is True
        self.last_ephemeral = content
        self.last_embed = embed


async def _eventually(predicate, timeout: float = 2.0) -> None:
    """Wait for a coalesced background edit instead of a fixed sleep (flaky under load)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate() and loop.time() < deadline:
        await asyncio.sleep(0.01)
    # Let anything scheduled right after the edit settle too.
    await asyncio.sleep(0.06)


def _cog(channel_or_channels):
    return Daily18Cog(_FakeBot(channel_or_channels))


@pytest.fixture(autouse=True)
def _bez_discordu(monkeypatch):
    monkeypatch.setattr(modul.discord, "TextChannel", _FakeKanal)
    monkeypatch.setattr(modul.discord, "Member", SimpleNamespace)
    monkeypatch.setattr(modul, "TARGET_GUILD_ID", 1234, raising=False)
    # Posting-path assertions must not depend on the runner's wall-clock hour.
    monkeypatch.setattr(modul, "HODINA", 0)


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


def _submission_record(*, status=SubmissionStatus.APPROVED) -> SubmissionRecord:
    return SubmissionRecord(
        id=91,
        guild_id=1234,
        submitter_id=5678,
        feed="holka",
        source_kind="redgifs",
        source_id="Abc123",
        canonical_url="https://www.redgifs.com/watch/Abc123",
        tags=("female", "solo"),
        note="bezpečný návrh",
        status=status,
        reviewer_id=None,
        review_reason=None,
        created_at=datetime(2026, 8, 11, 10, tzinfo=UTC),
        reviewed_at=datetime(2026, 8, 11, 11, tzinfo=UTC),
        used_at=None,
        used_message_id=None,
    )


def _validated_submission() -> SubmissionValidation:
    source = SubmissionSource("holka", "redgifs", "Abc123", "https://www.redgifs.com/watch/Abc123")
    return SubmissionValidation(
        ValidatedSubmission(
            source=source,
            media_key="redgifs:Abc123",
            tags=("female", "solo"),
            redgifs=_media(),
            attachment=b"validated-gif",
            attachment_filename="submission-Abc123.gif",
        ),
        None,
    )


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

    async def approved(_conn, *, guild_id, feed, exclude_ids=()):
        assert _conn is conn
        return None

    async def last_source(_conn, *, guild_id, feed):
        assert _conn is conn
        return None

    commit_mock = commit or AsyncMock(return_value=True)
    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(post_lock))
    monkeypatch.setattr(Daily18Queries, "videne_globalne", staticmethod(seen))
    monkeypatch.setattr(Daily18Queries, "videne_pro_feed", staticmethod(seen_feed))
    monkeypatch.setattr(Daily18Queries, "nahled_poradi", staticmethod(order))
    monkeypatch.setattr(Daily18Queries, "stav_na_conn", staticmethod(state), raising=False)
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", staticmethod(approved))
    monkeypatch.setattr(Daily18Queries, "posledni_source", staticmethod(last_source))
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
        KOCKA_KANAL: _FakeKanal(nsfw=True, channel_id=KOCKA_KANAL, tracker=tracker),
    }
    cog = _cog(channels)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    monkeypatch.setattr(
        Daily18Queries,
        "nacti_learning_profile",
        AsyncMock(return_value=LearningProfile.neutral("anime", frozen=True)),
    )
    _db(monkeypatch)

    results = await asyncio.gather(cog.posli(HOLKA), cog.posli(KOCKOHOLKA))

    assert results == ["odesláno", "odesláno"]
    assert tracker.max_active == 1


@pytest.mark.asyncio
async def test_zrusena_mistnost_se_nikdy_neposle(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KOCKA_KANAL)
    cog = _cog(channel)
    prepare = AsyncMock()
    monkeypatch.setattr(cog, "_priprav", prepare)
    _db(monkeypatch)

    assert await cog.posli(ZRUSENY_KLUK) == "neznámé krmivo"
    prepare.assert_not_awaited()
    assert channel.poslano == []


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
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=None))
    monkeypatch.setattr(Daily18Queries, "posledni_source", AsyncMock(return_value=None))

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
    cog.service.anime_obrazek.assert_awaited_once_with(set(), profile=None, rng=cog._rng)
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
    assert "Solo Female" in {rule.query for rule in REDGIFS_POLICIES["holka"].rules}


def test_aktivni_jsou_jen_holka_a_kockoholka():
    krmiva = {feed.klic: feed for feed in modul._krmiva()}

    assert set(krmiva) == {"holka", "anime"}
    assert set(modul.AKTIVNI_FEEDY) == {"holka", "anime"}
    assert krmiva["anime"].nadpis == "🐱 Kočkoholka dne"
    assert krmiva["holka"].nadpis == "💃 Holka dne"
    cog = _cog(_FakeKanal(nsfw=True))
    assert set(cog._feed_locks) == {"holka", "anime"}


def _vsechny_prikazy():
    cog_cls = modul.Daily18Cog
    group = cog_cls.daily18
    return group, {command.name: command for command in group.commands}


def test_prikazy_nenabizeji_zrusene_mistnosti():
    _group, commands = _vsechny_prikazy()
    for command in (*commands.values(), modul.Daily18Cog.submit):
        for parameter in command.parameters:
            if parameter.name == "feed":
                assert {choice.value for choice in parameter.choices} == {"holka", "anime"}
                assert {choice.name for choice in parameter.choices} == {
                    "Holka dne",
                    "Kočkoholka dne",
                }


def test_staff_skupina_je_jen_pro_spravce_a_submit_je_samostatny():
    group, commands = _vsechny_prikazy()

    assert group.default_permissions is not None
    assert group.default_permissions.manage_guild is True
    assert group.guild_only is True
    assert "submit" not in commands
    assert set(commands) == {
        "status",
        "preview",
        "queue",
        "review",
        "post_now",
        "algorithm",
        "pause",
    }
    submit = modul.Daily18Cog.submit
    assert isinstance(submit, app_commands.Command)
    assert submit.name == "nsfw-submit"
    assert submit.parent is None
    assert submit.guild_only is True
    assert submit.default_permissions is None


def test_vsechny_parametry_maji_anglicky_popis():
    _group, commands = _vsechny_prikazy()
    for command in (*commands.values(), modul.Daily18Cog.submit):
        assert command.description and command.description.isascii(), command.name
        for parameter in command.parameters:
            assert parameter.description and parameter.description != "…", (
                command.name,
                parameter.name,
            )
            assert parameter.description.isascii(), (command.name, parameter.name)
            assert parameter.name.isascii()


def test_planovani_bezi_v_prazskem_case(monkeypatch):
    assert str(modul.PLANOVACI_TZ) in {"Europe/Prague", "UTC"}
    ted = modul._ted_praha()
    assert ted.tzinfo is not None
    assert ted.utcoffset() == datetime.now(modul.PLANOVACI_TZ).utcoffset()


def test_prazsky_cas_rozhoduje_o_hodine():
    from zoneinfo import ZoneInfo

    try:
        praha = ZoneInfo("Europe/Prague")
    except Exception:  # pragma: no cover - bare Windows without tzdata
        pytest.skip("tzdata není k dispozici")
    # 06:30 UTC in summer is 08:30 in Prague: with HODINA=8 it should be sent.
    utc = datetime(2026, 8, 4, 6, 30, tzinfo=UTC)
    assert modul.ma_se_poslat(ted=utc.astimezone(praha), hodina=8, posledni=None) is True
    assert modul.ma_se_poslat(ted=utc, hodina=8, posledni=None) is False
    # 23:30 UTC is already the next day in Prague - the last post date is taken in Prague time.
    pozde = datetime(2026, 8, 4, 23, 30, tzinfo=UTC).astimezone(praha)
    assert pozde.date() == date(2026, 8, 5)
    assert modul.ma_se_poslat(ted=pozde, hodina=0, posledni=date(2026, 8, 4)) is True


@pytest.mark.asyncio
async def test_smycka_pouziva_prazsky_cas_a_jen_aktivni_mistnosti(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True))
    seen_ted = []
    stav_feeds = []

    def fake_ma_se_poslat(*, ted, hodina, posledni):
        seen_ted.append(ted)
        return False

    async def fake_stav(_pool, feed):
        stav_feeds.append(feed)
        return None, False

    monkeypatch.setattr(modul, "ma_se_poslat", fake_ma_se_poslat)
    monkeypatch.setattr(Daily18Queries, "stav", staticmethod(fake_stav))
    monkeypatch.setattr(Daily18Queries, "uklid", AsyncMock(return_value=0))
    monkeypatch.setattr(modul.database_service, "pool", object())

    await cog.smycka.coro(cog)

    assert stav_feeds == ["holka", "anime"]
    assert seen_ted and all(ted.tzinfo is modul.PLANOVACI_TZ for ted in seen_ted)


@pytest.mark.asyncio
async def test_preview_mimo_cilovy_nsfw_kanal_nestahuje_obsah():
    cog = _cog(_FakeKanal(nsfw=True, channel_id=999))
    interaction = _FakeInteraction(channel_id=999)
    cog._priprav = AsyncMock()

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    cog._priprav.assert_not_awaited()
    assert "cílovém 18+ kanálu" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_preview_mimo_nsfw_cilovy_kanal_nestahuje_obsah():
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=False, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    cog._priprav = AsyncMock()

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    cog._priprav.assert_not_awaited()
    assert "cílovém 18+ kanálu" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_preview_nemeni_db_ani_poradi(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    channel = _FakeKanal(nsfw=True, channel_id=feed.kanal_id)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs_with_fact)
    commit = AsyncMock()
    next_order = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "zapis_uspesny_post", commit)
    monkeypatch.setattr(Daily18Queries, "nahled_poradi", next_order)

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    commit.assert_not_awaited()
    next_order.assert_not_awaited()
    assert channel.poslano == []
    assert interaction.last_embed.fields
    fields = {field.name: field.value for field in interaction.last_embed.fields}
    assert fields["Kategorie"] == "Solo Female"
    assert fields["Tagy"] == "female, solo"
    assert "cs.wikipedia.org/wiki/" in fields["💡 Věděli jste?"]


@pytest.mark.asyncio
async def test_preview_preda_selectoru_globalni_historie_medii_i_faktu_bez_zapisu(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    events: list[str] = []
    conn, commit = _db(monkeypatch, events=events)
    media_seen = {"redgifs:already-used"}
    fact_seen = {"wikimedia:already-used"}

    async def seen(actual_conn, prefix):
        assert actual_conn is conn
        events.append(f"seen:{prefix}")
        return media_seen if prefix == "redgifs:%" else fact_seen

    async def prepare(krmivo, actual_media_seen, actual_fact_seen, **_kwargs):
        assert krmivo.klic == feed.klic
        assert actual_media_seen == media_seen
        assert actual_fact_seen == fact_seen
        events.append("prepare")
        return await _prepared_redgifs_with_fact()

    monkeypatch.setattr(Daily18Queries, "videne_globalne", staticmethod(seen))
    monkeypatch.setattr(cog, "_priprav", prepare)

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert interaction.last_embed is not None
    commit.assert_not_awaited()
    assert events == [
        "advisory_acquire",
        "seen:redgifs:%",
        "seen:wikimedia:%",
        "prepare",
        "advisory_release",
    ]


@pytest.mark.asyncio
async def test_preview_neukaze_jiz_videne_redgifs_medium(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    diagnostics = SelectionDiagnostics()
    diagnostics.reject("already_seen")

    async def select(*, global_seen, **_kwargs):
        assert global_seen == {"redgifs:Abc123"}
        return None, diagnostics

    monkeypatch.setattr(
        Daily18Queries,
        "videne_globalne",
        AsyncMock(side_effect=[{"redgifs:Abc123"}, {"wikimedia:fact123"}]),
    )
    monkeypatch.setattr(cog.service, "redgifs_video", AsyncMock(side_effect=select))

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert interaction.last_embed is None
    assert "already_seen=1" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_preview_drzi_processovy_lock_pred_postgresem_a_uvolni_je_pred_odpovedi(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    channel = _FakeKanal(nsfw=True, channel_id=feed.kanal_id)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    events: list[str] = []
    pool = object()
    conn = object()
    monkeypatch.setattr(modul.database_service, "pool", pool)

    class TrackingLock:
        async def __aenter__(self):
            events.append("global_enter")
            return self

        async def __aexit__(self, *_args):
            events.append("global_exit")
            return False

    @asynccontextmanager
    async def post_lock(actual_pool):
        assert actual_pool is pool
        events.append("post_enter")
        try:
            yield conn
        finally:
            events.append("post_exit")

    async def seen(actual_conn, prefix):
        assert actual_conn is conn
        events.append(f"seen:{prefix}")
        return set()

    async def prepare(*_args, **_kwargs):
        events.append("prepare")
        return await _prepared_redgifs()

    async def followup(content=None, *, embed=None, ephemeral=False, **_kwargs):
        events.append("followup")
        assert embed is not None
        assert ephemeral is True
        assert events == [
            "global_enter",
            "post_enter",
            "seen:redgifs:%",
            "seen:wikimedia:%",
            "prepare",
            "post_exit",
            "global_exit",
            "followup",
        ]
        interaction._record(content=content, embed=embed, ephemeral=ephemeral)

    cog._global_post_lock = TrackingLock()
    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(post_lock))
    monkeypatch.setattr(Daily18Queries, "videne_globalne", staticmethod(seen))
    monkeypatch.setattr(cog, "_learning_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(cog, "_priprav", prepare)
    monkeypatch.setattr(interaction.followup, "send", followup)

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert interaction.last_embed is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["permission", "member"])
async def test_preview_po_selektoru_odmitne_odebrane_admin_opravneni_bez_drzeni_locku(
    monkeypatch, revocation
):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    channel = _FakeKanal(nsfw=True, channel_id=feed.kanal_id)
    member: SimpleNamespace | None = SimpleNamespace(
        id=5678, guild_permissions=SimpleNamespace(manage_guild=True)
    )
    channel.guild.get_member = lambda _user_id: member
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    events: list[str] = []
    pool = object()
    conn = object()
    monkeypatch.setattr(modul.database_service, "pool", pool)

    class TrackingLock:
        async def __aenter__(self):
            events.append("global_enter")
            return self

        async def __aexit__(self, *_args):
            events.append("global_exit")
            return False

    @asynccontextmanager
    async def post_lock(_pool):
        events.append("post_enter")
        try:
            yield conn
        finally:
            events.append("post_exit")

    async def prepare(*_args, **_kwargs):
        nonlocal member
        if revocation == "permission":
            assert member is not None
            member.guild_permissions.manage_guild = False
        else:
            member = None
        return await _prepared_redgifs()

    async def followup(content=None, *, embed=None, ephemeral=False, **_kwargs):
        events.append("followup")
        assert content is not None
        assert embed is None
        assert ephemeral is True
        assert events[-3:] == ["post_exit", "global_exit", "followup"]
        interaction._record(content=content, embed=embed, ephemeral=ephemeral)

    cog._global_post_lock = TrackingLock()
    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(post_lock))
    monkeypatch.setattr(Daily18Queries, "videne_globalne", AsyncMock(return_value=set()))
    monkeypatch.setattr(cog, "_learning_profile", AsyncMock(return_value=None))
    monkeypatch.setattr(cog, "_priprav", prepare)
    monkeypatch.setattr(interaction.followup, "send", followup)

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert interaction.last_embed is None
    assert "cílovém 18+ kanálu" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_preview_znovu_overi_nsfw_a_scope_pred_zobrazenim(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    channel = _FakeKanal(nsfw=True, channel_id=feed.kanal_id, nsfw_sequence=[True, False])
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs_with_fact)

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert interaction.last_embed is None
    assert "cílovém 18+ kanálu" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_uspesny_preview_neprepise_posledni_produkci_diagnostiku(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    production_diagnostics = SelectionDiagnostics()
    production_diagnostics.reject("already_seen")
    preview_diagnostics = SelectionDiagnostics()
    preview_diagnostics.reject("unsafe_age")
    cog._last_diagnostics["holka"] = production_diagnostics
    cog.service.redgifs_video = AsyncMock(return_value=(_media(), preview_diagnostics))
    cog.service.fakt = AsyncMock(return_value=None)

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert cog._last_diagnostics["holka"] is production_diagnostics
    assert interaction.last_embed is not None


@pytest.mark.asyncio
async def test_neuspesny_preview_neprepise_posledni_produkci_diagnostiku(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    production_diagnostics = SelectionDiagnostics()
    production_diagnostics.reject("already_seen")
    preview_diagnostics = SelectionDiagnostics()
    preview_diagnostics.reject("unsafe_age")
    cog._last_diagnostics["holka"] = production_diagnostics
    cog.service.redgifs_video = AsyncMock(return_value=(None, preview_diagnostics))

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert cog._last_diagnostics["holka"] is production_diagnostics
    assert "unsafe_age=1" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_preview_soubeh_se_schedulerem_neprepise_jeho_diagnostiku(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    preview_started = asyncio.Event()
    release_preview = asyncio.Event()
    preview_diagnostics = SelectionDiagnostics()
    preview_diagnostics.reject("unsafe_age")
    scheduler_diagnostics = SelectionDiagnostics()
    scheduler_diagnostics.reject("already_seen")
    calls = 0

    async def select(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            preview_started.set()
            await release_preview.wait()
            return _media(), preview_diagnostics
        return None, scheduler_diagnostics

    cog.service.redgifs_video = AsyncMock(side_effect=select)
    cog.service.fakt = AsyncMock(return_value=None)
    _db(monkeypatch)
    preview = asyncio.create_task(
        cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))
    )
    await preview_started.wait()

    scheduler = asyncio.create_task(cog.posli(feed))
    await asyncio.sleep(0)
    assert scheduler.done() is False
    release_preview.set()
    await preview
    assert await scheduler == "zdroj nevrátil nic použitelného"

    assert cog._last_diagnostics["holka"] is scheduler_diagnostics


def test_daily18_skupina_je_guild_only_a_admin_checky_jsou_zaregistrovane():
    cog = _cog(_FakeKanal(nsfw=True))

    assert cog.daily18.guild_only is True
    assert len(cog.status.checks) == 1
    assert len(cog.preview.checks) == 1
    assert len(cog.queue.checks) == 1
    assert len(cog.review.checks) == 1
    assert len(cog.post_now.checks) == 1
    assert len(cog.pause.checks) == 1
    assert len(cog.algorithm.checks) == 1
    assert cog.submit.checks == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_name", "guild_id", "channel_id"),
    [
        ("post_now", 9999, KANAL),
        ("post_now", 1234, KANAL + 99),
        ("pause", 9999, KANAL),
    ],
)
async def test_post_now_a_pause_nemohou_mutovat_cil_z_ciziho_scope(
    monkeypatch, command_name, guild_id, channel_id
):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=channel_id, guild_id=guild_id)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])
    post = AsyncMock(return_value="odesláno")
    pause = AsyncMock()
    monkeypatch.setattr(cog, "posli", post)
    monkeypatch.setattr(Daily18Queries, "nastav_pauzu", pause)

    if command_name == "post_now":
        await cog.post_now.callback(
            cog, interaction, app_commands.Choice(name="holka", value="holka"), None
        )
    else:
        await cog.pause.callback(
            cog, interaction, app_commands.Choice(name="holka", value="holka"), True
        )

    post.assert_not_awaited()
    pause.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_now_znovu_overi_ciloveho_clena_pred_spotrebou_fronty(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    current_permissions = SimpleNamespace(manage_guild=True)
    channel.guild.get_member = lambda user_id: SimpleNamespace(
        id=user_id, guild_permissions=current_permissions
    )
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])
    _db(monkeypatch)

    async def revoke_after_seen(*_args, **_kwargs):
        current_permissions.manage_guild = False
        return set()

    approved = AsyncMock(return_value=_submission_record())
    monkeypatch.setattr(Daily18Queries, "videne_globalne", revoke_after_seen)
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", approved)

    await cog.post_now.callback(
        cog,
        interaction,
        app_commands.Choice(name="holka", value="holka"),
        app_commands.Choice(name="queue", value="submission"),
    )

    approved.assert_not_awaited()
    assert channel.poslano == []


@pytest.mark.asyncio
async def test_post_now_znovu_overi_ciloveho_clena_tesne_pred_sendem(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    current_permissions = SimpleNamespace(manage_guild=True)
    channel.guild.get_member = lambda user_id: SimpleNamespace(
        id=user_id, guild_permissions=current_permissions
    )
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])
    _db(monkeypatch)

    async def prepare_then_revoke(*_args, **_kwargs):
        current_permissions.manage_guild = False
        return await _prepared_redgifs()

    monkeypatch.setattr(cog, "_priprav", prepare_then_revoke)
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock(return_value=None))

    await cog.post_now.callback(
        cog, interaction, app_commands.Choice(name="holka", value="holka"), None
    )

    assert channel.poslano == []


@pytest.mark.asyncio
async def test_priprav_preda_learning_profile_jen_redgifs_selectoru():
    cog = _cog(_FakeKanal(nsfw=True))
    profile = LearningProfile.neutral("holka")
    cog.service.redgifs_video = AsyncMock(return_value=(_media(), SelectionDiagnostics()))
    cog.service.fakt = AsyncMock(return_value=None)

    await cog._priprav(HOLKA, set(), set(), profile=profile)

    assert cog.service.redgifs_video.await_args.kwargs["profile"] is profile


@pytest.mark.asyncio
async def test_algorithm_freeze_is_admin_scoped_ephemeral_and_hides_voters(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id, user_id=99)
    profile = LearningProfile.from_aggregates(
        "holka",
        configured_queries=tuple(rule.query for rule in REDGIFS_POLICIES["holka"].rules),
        query_rows=({"query": "Solo Female", "likes": 8, "dislikes": 0},),
        tag_rows=({"tag": "solo", "likes": 8, "dislikes": 0, "voters": 5},),
        eligible_vote_count=8,
    )
    load = AsyncMock(return_value=profile)
    freeze = AsyncMock()
    _db(monkeypatch)
    monkeypatch.setattr(Daily18Queries, "nacti_learning_profile", load)
    monkeypatch.setattr(Daily18Queries, "nastav_learning_frozen", freeze)

    await cog.algorithm.callback(
        cog, interaction, app_commands.Choice(name="holka", value="holka"), True
    )

    assert interaction.deferred_ephemeral is True
    assert freeze.await_args.kwargs == {
        "guild_id": 1234,
        "feed": "holka",
        "frozen": True,
        "updated_by": 99,
    }
    assert load.await_count == 1
    rendered = "\n".join(field.value for field in interaction.last_embed.fields)
    assert "Solo Female" in rendered
    assert "99" not in rendered


@pytest.mark.asyncio
async def test_queue_post_necte_learning_profile_ani_pri_validaci_navrhu(monkeypatch):
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    _db(monkeypatch)
    record = _submission_record()
    prepared = await _prepared_redgifs()
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=record))
    monkeypatch.setattr(cog, "_dalsi_platny_navrh", AsyncMock(return_value=(prepared, record)))
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    profile = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "nacti_learning_profile", profile)

    assert await cog.posli(HOLKA, rucne=True, source=QueueSource.QUEUE) == "odesláno"

    profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_queue_post_necte_learning_profile(monkeypatch):
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    _db(monkeypatch)
    record = _submission_record()
    prepared = await _prepared_redgifs()
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=record))
    monkeypatch.setattr(Daily18Queries, "posledni_source", AsyncMock(return_value=QueueSource.AUTO))
    monkeypatch.setattr(cog, "_dalsi_platny_navrh", AsyncMock(return_value=(prepared, record)))
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    profile = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "nacti_learning_profile", profile)

    assert await cog.posli(HOLKA) == "odesláno"

    profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_anime_post_cte_learning_profile_a_preda_ho_vyberu(monkeypatch):
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    _db(monkeypatch)
    learned = LearningProfile("anime", tag_affinities=(("cat_ears", 0.5),))
    prepare = AsyncMock(return_value=await _prepared_redgifs())
    monkeypatch.setattr(cog, "_priprav", prepare)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    profile = AsyncMock(return_value=learned)
    monkeypatch.setattr(Daily18Queries, "nacti_learning_profile", profile)

    await cog.posli(ANIME)

    profile.assert_awaited_once()
    assert profile.await_args.args[2] == "anime"
    assert prepare.await_args.kwargs["profile"] is learned


@pytest.mark.asyncio
async def test_zmrazeny_anime_learning_vybira_bez_profilu(monkeypatch):
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    _db(monkeypatch)
    prepare = AsyncMock(return_value=await _prepared_redgifs())
    monkeypatch.setattr(cog, "_priprav", prepare)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    monkeypatch.setattr(
        Daily18Queries,
        "nacti_learning_profile",
        AsyncMock(return_value=LearningProfile.neutral("anime", frozen=True)),
    )

    await cog.posli(ANIME)

    assert "profile" not in prepare.await_args.kwargs


@pytest.mark.asyncio
async def test_anime_learning_db_chyba_spadne_na_neutralni_vyber(monkeypatch):
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    _db(monkeypatch)
    prepare = AsyncMock(return_value=await _prepared_redgifs())
    monkeypatch.setattr(cog, "_priprav", prepare)
    monkeypatch.setattr(cog, "_ozdob", AsyncMock(return_value={"embed": discord.Embed()}))
    monkeypatch.setattr(
        Daily18Queries, "nacti_learning_profile", AsyncMock(side_effect=RuntimeError("db"))
    )

    assert await cog.posli(ANIME) == "odesláno"
    assert "profile" not in prepare.await_args.kwargs


@pytest.mark.asyncio
async def test_anime_priprava_preda_profil_sluzbe():
    cog = _cog(_FakeKanal(nsfw=True))
    learned = LearningProfile("anime", tag_affinities=(("maid", 0.5),))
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

    await cog._priprav(ANIME, set(), set(), profile=learned)

    assert cog.service.anime_obrazek.await_args.kwargs["profile"] is learned


@pytest.mark.asyncio
async def test_algorithm_funguje_i_pro_kockoholku(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "anime")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id, user_id=99)
    profile = LearningProfile(
        "anime",
        tag_affinities=(("cat_ears", 0.5), ("maid", -0.25)),
        eligible_vote_count=4,
    )
    load = AsyncMock(return_value=profile)
    freeze = AsyncMock()
    _db(monkeypatch)
    monkeypatch.setattr(Daily18Queries, "nacti_learning_profile", load)
    monkeypatch.setattr(Daily18Queries, "nastav_learning_frozen", freeze)

    await cog.algorithm.callback(
        cog, interaction, app_commands.Choice(name="Kočkoholka dne", value="anime"), False
    )

    assert freeze.await_args.kwargs["feed"] == "anime"
    assert load.await_args.args[2] == "anime"
    fields = {field.name: field.value for field in interaction.last_embed.fields}
    assert "Aktivní learning" in fields["Stav"]
    tagy = fields[next(name for name in fields if name.startswith("Tagové"))]
    assert "+ cat_ears" in tagy and "- maid" in tagy
    assert "Výběr" in fields


@pytest.mark.asyncio
async def test_algorithm_rechecks_current_nsfw_scope_before_response(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id, nsfw_sequence=[True, True, False]))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    monkeypatch.setattr(
        Daily18Queries,
        "nacti_learning_profile",
        AsyncMock(return_value=LearningProfile.neutral("holka", frozen=True)),
    )

    await cog.algorithm.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert interaction.last_embed is None
    assert "už není v povoleném" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_algorithm_frozen_profile_keeps_aggregate_diagnostics_and_full_formula(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    profile = LearningProfile(
        "holka",
        query_multipliers=(("Solo Female", 1.2),),
        tag_affinities=(("female", -0.25), ("solo", 0.5)),
        eligible_vote_count=12,
        frozen=True,
    )
    monkeypatch.setattr(Daily18Queries, "nacti_learning_profile", AsyncMock(return_value=profile))

    await cog.algorithm.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    fields = {field.name: field.value for field in interaction.last_embed.fields}
    assert "12" in fields["Stav"]
    assert "+ solo" in fields[next(name for name in fields if name.startswith("Tagové"))]
    assert "- female" in fields[next(name for name in fields if name.startswith("Tagové"))]
    assert "1 + 1.20*signal, 0.40, 2.00" in interaction.last_embed.footer.text
    assert "min. 3 různí voliči" in interaction.last_embed.footer.text
    assert "+8)" in interaction.last_embed.footer.text
    assert "0.75*signal" in interaction.last_embed.footer.text


@pytest.mark.asyncio
async def test_algorithm_refuses_revoked_cached_member_before_freeze_or_audit(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    channel = _FakeKanal(nsfw=True, channel_id=feed.kanal_id)
    member = SimpleNamespace(id=5678, guild_permissions=SimpleNamespace(manage_guild=True))
    channel.guild.get_member = lambda _user_id: member
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    freeze = AsyncMock()
    audit = Mock()

    @asynccontextmanager
    async def delayed_post_lock(_pool):
        member.guild_permissions.manage_guild = False
        yield object()

    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(delayed_post_lock))
    monkeypatch.setattr(Daily18Queries, "nastav_learning_frozen", freeze)
    monkeypatch.setattr(modul.logger, "info", audit)

    await cog.algorithm.callback(
        cog, interaction, app_commands.Choice(name="holka", value="holka"), True
    )

    freeze.assert_not_awaited()
    audit.assert_not_called()
    assert interaction.last_embed is None
    assert "povoleném 18+ scope" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_algorithm_member_denial_releases_locks_before_failing_followup(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    channel = _FakeKanal(nsfw=True, channel_id=feed.kanal_id)
    member = SimpleNamespace(id=5678, guild_permissions=SimpleNamespace(manage_guild=True))
    channel.guild.get_member = lambda _user_id: member
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    events: list[str] = []
    freeze = AsyncMock()
    audit = Mock()

    class TrackingLock:
        async def __aenter__(self):
            events.append("global_enter")
            return self

        async def __aexit__(self, *_args):
            events.append("global_exit")
            return False

    @asynccontextmanager
    async def post_lock(_pool):
        events.append("post_enter")
        member.guild_permissions.manage_guild = False
        try:
            yield object()
        finally:
            events.append("post_exit")

    async def failing_followup(*_args, **_kwargs):
        events.append("followup")
        assert events == ["global_enter", "post_enter", "post_exit", "global_exit", "followup"]
        raise discord.HTTPException(SimpleNamespace(status=500, reason="test"), "test")

    cog._global_post_lock = TrackingLock()
    monkeypatch.setattr(Daily18Queries, "post_lock", staticmethod(post_lock))
    monkeypatch.setattr(Daily18Queries, "nastav_learning_frozen", freeze)
    monkeypatch.setattr(modul.logger, "info", audit)
    monkeypatch.setattr(interaction.followup, "send", failing_followup)

    with pytest.raises(discord.HTTPException):
        await cog.algorithm.callback(
            cog, interaction, app_commands.Choice(name="holka", value="holka"), True
        )

    freeze.assert_not_awaited()
    audit.assert_not_called()
    assert interaction.last_embed is None
    assert events == ["global_enter", "post_enter", "post_exit", "global_exit", "followup"]
    async with cog._global_post_lock:
        events.append("other_lifecycle")
    assert events[-2:] == ["other_lifecycle", "global_exit"]


@pytest.mark.asyncio
async def test_status_a_preview_odmitnou_neprivilegovaneho_uzivatele_server_side():
    cog = _cog(_FakeKanal(nsfw=True))
    interaction = SimpleNamespace(permissions=SimpleNamespace(manage_guild=False))

    for command in (cog.status, cog.preview, cog.queue, cog.review, cog.post_now, cog.pause):
        with pytest.raises(app_commands.MissingPermissions):
            await command.checks[0](interaction)


async def _pripraveny_preview(media):
    return modul.PreparedDailyPost(
        media_key=media.key,
        fact=None,
        diagnostics=SelectionDiagnostics(selected_id=media.id),
        redgifs=media,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tag_length", [1024, 1025])
async def test_preview_tagy_respektuji_limit_discord_fieldu(monkeypatch, tag_length):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    media = replace(_media(), tags=("t" * tag_length,))
    monkeypatch.setattr(cog, "_priprav", lambda *_args: _pripraveny_preview(media))

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    if tag_length == 1024:
        fields = {field.name: field.value for field in interaction.last_embed.fields}
        assert fields["Tagy"] == "t" * 1024
    else:
        assert interaction.last_embed is None
        assert "nelze bezpečně zobrazit" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_preview_escapuje_markdown_autora_a_odmitne_prilis_dlouheho(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    unsafe_author = "creator](https://evil.example)"
    media = replace(_media(), author=unsafe_author)
    monkeypatch.setattr(cog, "_priprav", lambda *_args: _pripraveny_preview(media))

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    fields = {field.name: field.value for field in interaction.last_embed.fields}
    assert fields["Tvůrce"] == f"[creator\\]\\(https://evil.example\\)]({media.page_url}) ✅"

    base_length = len(f"[]({media.page_url}) ✅")
    too_long_media = replace(_media(), author="a" * (1025 - base_length))
    second = _FakeInteraction(channel_id=feed.kanal_id)
    monkeypatch.setattr(cog, "_priprav", lambda *_args: _pripraveny_preview(too_long_media))

    await cog.preview.callback(cog, second, app_commands.Choice(name="holka", value="holka"))

    assert second.last_embed is None
    assert "nelze bezpečně zobrazit" in second.last_ephemeral


@pytest.mark.asyncio
@pytest.mark.parametrize("submission", [False, True])
async def test_produkci_redgifs_embed_escapuje_markdown_autora(monkeypatch, submission):
    cog = _cog(_FakeKanal(nsfw=True))
    media = replace(_media(), author="creator](https://evil.example)")
    prepared = modul.PreparedDailyPost(
        media_key=media.key,
        fact=None,
        diagnostics=SelectionDiagnostics(selected_id=media.id),
        redgifs=media,
        submission_attachment=(b"gif" if submission else None),
        submission_attachment_filename=("safe.gif" if submission else None),
    )
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock(return_value=None))

    payload = await cog._ozdob(prepared, HOLKA, 1, 8 * 1024 * 1024)

    creator_values = [
        field.value for field in payload["embed"].fields if field.name in {"Tvůrce", "Tvurce"}
    ]
    assert creator_values == [f"[creator\\]\\(https://evil.example\\)]({media.page_url}) ✅"]


@pytest.mark.asyncio
@pytest.mark.parametrize("submission", [False, True])
async def test_produkci_redgifs_embed_vynecha_prilis_dlouheho_autora_bez_selhani(
    monkeypatch, submission
):
    cog = _cog(_FakeKanal(nsfw=True))
    media = replace(_media(), author="a" * 2000)
    prepared = modul.PreparedDailyPost(
        media_key=media.key,
        fact=None,
        diagnostics=SelectionDiagnostics(selected_id=media.id),
        redgifs=media,
        submission_attachment=(b"gif" if submission else None),
        submission_attachment_filename=("safe.gif" if submission else None),
    )
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock(return_value=None))

    payload = await cog._ozdob(prepared, HOLKA, 1, 8 * 1024 * 1024)

    assert not {field.name for field in payload["embed"].fields} & {"Tvůrce", "Tvurce"}


@pytest.mark.asyncio
@pytest.mark.parametrize("author", [123, ["creator"], {"name": "creator"}])
async def test_produkci_redgifs_embed_vynecha_malformed_autora_bez_selhani(monkeypatch, author):
    cog = _cog(_FakeKanal(nsfw=True))
    media = replace(_media(), author=author)
    prepared = modul.PreparedDailyPost(
        media_key=media.key,
        fact=None,
        diagnostics=SelectionDiagnostics(selected_id=media.id),
        redgifs=media,
    )
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock(return_value=None))

    payload = await cog._ozdob(prepared, HOLKA, 1, 8 * 1024 * 1024)

    assert not {field.name for field in payload["embed"].fields} & {"Tvůrce", "Tvurce"}


@pytest.mark.asyncio
async def test_preview_odmitne_nekanonickou_redgifs_link_destinaci(monkeypatch):
    feed = next(item for item in modul._krmiva() if item.klic == "holka")
    cog = _cog(_FakeKanal(nsfw=True, channel_id=feed.kanal_id))
    interaction = _FakeInteraction(channel_id=feed.kanal_id)
    _db(monkeypatch)
    injected_id = "Abc123)[x](https://evil.example)"
    media = replace(
        _media(),
        id=injected_id,
        page_url=f"https://www.redgifs.com/watch/{injected_id}",
    )
    monkeypatch.setattr(cog, "_priprav", lambda *_args: _pripraveny_preview(media))

    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))

    assert interaction.last_embed is None
    assert "nelze bezpečně zobrazit" in interaction.last_ephemeral
    assert "evil.example" not in interaction.last_ephemeral


def test_diagnostika_ukaze_konkretni_pocty():
    diagnostics = SelectionDiagnostics()
    diagnostics.reject("unsafe_age")
    diagnostics.reject("unsafe_age")
    diagnostics.reject("already_seen")

    assert format_diagnostics(diagnostics) == "unsafe_age=2, already_seen=1"


def test_diagnostika_ma_stabilni_poradi_nezavisle_na_poradi_odmitnuti():
    diagnostics = SelectionDiagnostics()
    diagnostics.reject("already_seen")
    diagnostics.reject("unsafe_age")
    diagnostics.reject("unsafe_age")

    assert format_diagnostics(diagnostics) == "unsafe_age=2, already_seen=1"


@pytest.mark.asyncio
async def test_status_ukazuje_schvalene_dotazy_overeni_a_posledni_diagnostiku(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True, channel_id=HOLKA.kanal_id))
    interaction = _FakeInteraction(channel_id=HOLKA.kanal_id)
    diagnostics = SelectionDiagnostics()
    diagnostics.reject("unsafe_age")
    diagnostics.reject("already_seen")
    cog._last_diagnostics["holka"] = diagnostics

    async def state(_pool, _feed):
        return date(2026, 8, 10), False

    monkeypatch.setattr(Daily18Queries, "stav", staticmethod(state))

    await cog.status.callback(cog, interaction)

    fields = {field.name: field.value for field in interaction.last_embed.fields}
    holka = next(value for name, value in fields.items() if "Holka dne" in name)
    assert "Solo Female, Natural Tits, MILF, Boobs" in holka
    assert "Ověření tvůrce: povinné" in holka
    assert "Naposledy: 2026-08-10" in holka
    assert "already_seen=1, unsafe_age=1" in holka


@pytest.mark.asyncio
async def test_scheduler_loguje_agregovane_duvody_neuspesneho_vyberu(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True, channel_id=HOLKA.kanal_id))
    cog.embed_logger = SimpleNamespace(log_custom=AsyncMock())
    diagnostics = SelectionDiagnostics()
    diagnostics.reject("unsafe_age")
    diagnostics.reject("unsafe_age")
    diagnostics.reject("already_seen")
    cog._last_diagnostics["holka"] = diagnostics

    async def state(_pool, _feed):
        return None, False

    async def post(_krmivo):
        return "zdroj nevrátil nic použitelného"

    monkeypatch.setattr(Daily18Queries, "stav", staticmethod(state))
    monkeypatch.setattr(Daily18Queries, "uklid", AsyncMock(return_value=0))
    monkeypatch.setattr(cog, "posli", post)
    monkeypatch.setattr(modul, "ma_se_poslat", lambda **_kwargs: True)

    await cog.smycka.coro(cog)

    descriptions = [
        call.kwargs["description"] for call in cog.embed_logger.log_custom.await_args_list
    ]
    assert any("unsafe_age=2, already_seen=1" in description for description in descriptions)


def test_scheduler_nonselection_failure_nezdedi_stale_diagnostiku():
    cog = _cog(_FakeKanal(nsfw=True, channel_id=HOLKA.kanal_id))
    diagnostics = SelectionDiagnostics()
    diagnostics.reject("unsafe_age")
    cog._last_diagnostics[HOLKA.klic] = diagnostics

    assert (
        cog._popis_neuspesneho_vyberu(HOLKA, "databáze není dostupná") == "databáze není dostupná"
    )


class _RatingMember:
    def __init__(self, user_id: int, *, joined_at: datetime | None, bot: bool = False):
        self.id = user_id
        self.joined_at = joined_at
        self.bot = bot


class _RatingResponse:
    def __init__(self, events: list[str]):
        self.events = events

    async def defer(self, *, ephemeral: bool = False):
        assert ephemeral is True
        self.events.append("defer")


class _RatingFollowup:
    def __init__(self):
        self.messages: list[str] = []

    async def send(self, content=None, *, ephemeral: bool = False):
        assert ephemeral is True
        self.messages.append(content)


class _RatingMessage:
    def __init__(self, message_id: int = 555):
        self.id = message_id
        embed = discord.Embed(title="Holka dne #1", description="video")
        embed.add_field(name="Kategorie", value="Solo Female", inline=True)
        embed.add_field(name="Hodnocení", value="Zatím bez hlasů", inline=False)
        embed.add_field(name="💡 Věděli jste?", value="Celý fakt", inline=False)
        embed.set_image(url="attachment://holka.gif")
        embed.set_footer(text="RedGifs • /daily18")
        self.embeds = [embed]
        self.attachments = [SimpleNamespace(id=99)]
        self.edit = AsyncMock()


@pytest.mark.asyncio
async def test_hydrated_gif_attachment_obnovi_hodnoceni_pouze_pres_view():
    cog = _cog(_FakeKanal(nsfw=True))
    message = _RatingMessage()
    attachment = SimpleNamespace(
        id=99,
        filename="holka.gif",
        content_type="image/gif",
        url="https://cdn.discordapp.com/attachments/878010659424583711/99/holka.gif?ex=old",
        proxy_url="https://media.discordapp.net/attachments/878010659424583711/99/holka.gif?ex=old",
        read=AsyncMock(),
    )
    message.attachments = [attachment]
    message.embeds[0].set_image(
        url="https://cdn.discordapp.com/attachments/878010659424583711/99/holka.gif?ex=new&is=1"
    )

    cog._schedule_rating_edit(message.id, message, VoteSummary(3, 1))
    await _eventually(lambda: message.edit.await_count)

    message.edit.assert_awaited_once()
    assert set(message.edit.await_args.kwargs) == {"view"}
    view = message.edit.await_args.kwargs["view"]
    assert [item.label for item in view.children] == ["3", "1"]
    assert [item.custom_id for item in view.children] == [
        VOTE_UP_CUSTOM_ID,
        VOTE_DOWN_CUSTOM_ID,
    ]
    assert attachment.read.await_count == 0
    assert view.is_finished()


@pytest.mark.asyncio
async def test_hydrated_discord_gif_bez_visible_attachmentu_obnovi_pouze_view():
    """Discord hides an attachment while its GIF is still referenced by the embed."""
    cog = _cog(_FakeKanal(nsfw=True))
    message = _RatingMessage()
    message.attachments = []
    message.embeds = [
        discord.Embed.from_dict(
            {
                "title": "Holka dne #11",
                "fields": [
                    {"name": "Kategorie", "value": "Solo Female", "inline": True},
                    {"name": "💡 Věděli jste?", "value": "Celý fakt", "inline": False},
                ],
                "image": {
                    "url": (
                        "https://cdn.discordapp.com/attachments/"
                        f"{KANAL}/1537395476289036390/holka.gif?ex=live&is=1"
                    ),
                    "proxy_url": (
                        "https://media.discordapp.net/attachments/"
                        f"{KANAL}/1537395476289036390/holka.gif?ex=live&is=1"
                    ),
                    "content_type": "image/gif",
                },
            }
        )
    ]

    cog._schedule_rating_edit(message.id, message, VoteSummary(1, 0))
    await _eventually(lambda: message.edit.await_count)

    message.edit.assert_awaited_once()
    assert set(message.edit.await_args.kwargs) == {"view"}
    view = message.edit.await_args.kwargs["view"]
    assert [item.label for item in view.children] == ["1", "0"]
    assert [item.custom_id for item in view.children] == [
        VOTE_UP_CUSTOM_ID,
        VOTE_DOWN_CUSTOM_ID,
    ]
    assert view.is_finished()


def _rating_attachment(
    *,
    attachment_id: int = 99,
    filename: str = "holka.gif",
    content_type: str = "image/gif",
    url: str | None = None,
    proxy_url: str | None = None,
):
    path = f"https://cdn.discordapp.com/attachments/{KANAL}/{attachment_id}/{filename}"
    return SimpleNamespace(
        id=attachment_id,
        filename=filename,
        content_type=content_type,
        url=url or path,
        proxy_url=proxy_url or path.replace("cdn.discordapp.com", "media.discordapp.net"),
        read=AsyncMock(),
    )


@pytest.mark.parametrize(
    ("attachments", "expected"),
    [
        ([_rating_attachment(filename="holka.gif", content_type="image/gif")], True),
        ([_rating_attachment(filename="holka.GIF", content_type="image/gif")], True),
        ([_rating_attachment(filename="holka.jpg", content_type="image/jpeg")], False),
        ([_rating_attachment(filename="holka.gif", content_type="image/jpeg")], False),
        ([SimpleNamespace(filename=None, content_type="image/gif")], False),
        ([_rating_attachment(), _rating_attachment(attachment_id=100)], True),
    ],
)
def test_daily18_gif_classifier_is_bounded_and_fails_toward_no_media_edit(attachments, expected):
    assert modul._has_daily18_gif_attachment(attachments) is expected


@pytest.mark.asyncio
async def test_attachment_gif_obnovi_hodnoceni_pouze_pres_view():
    cog = _cog(_FakeKanal(nsfw=True))
    message = _RatingMessage()
    attachment = _rating_attachment()
    message.attachments = [attachment]

    cog._schedule_rating_edit(message.id, message, VoteSummary(2, 0))
    await _eventually(lambda: message.edit.await_count)

    message.edit.assert_awaited_once()
    assert set(message.edit.await_args.kwargs) == {"view"}
    view = message.edit.await_args.kwargs["view"]
    assert [item.label for item in view.children] == ["2", "0"]
    assert [item.custom_id for item in view.children] == [
        VOTE_UP_CUSTOM_ID,
        VOTE_DOWN_CUSTOM_ID,
    ]
    assert attachment.read.await_count == 0
    assert view.is_finished()


@pytest.mark.asyncio
async def test_ambiguous_gif_attachments_obnovi_hodnoceni_pouze_pres_view():
    cog = _cog(_FakeKanal(nsfw=True))
    message = _RatingMessage()
    attachments = [_rating_attachment(), _rating_attachment(attachment_id=100)]
    message.attachments = attachments

    cog._schedule_rating_edit(message.id, message, VoteSummary(2, 1))
    await _eventually(lambda: message.edit.await_count)

    message.edit.assert_awaited_once()
    assert set(message.edit.await_args.kwargs) == {"view"}
    view = message.edit.await_args.kwargs["view"]
    assert [item.label for item in view.children] == ["2", "1"]
    assert [item.custom_id for item in view.children] == [
        VOTE_UP_CUSTOM_ID,
        VOTE_DOWN_CUSTOM_ID,
    ]
    assert all(attachment.read.await_count == 0 for attachment in attachments)
    assert view.is_finished()


@pytest.mark.asyncio
async def test_jpg_attachment_obnovi_embed_a_zachova_prilohu():
    cog = _cog(_FakeKanal(nsfw=True))
    message = _RatingMessage()
    attachment = _rating_attachment(filename="holka.jpg", content_type="image/jpeg")
    message.attachments = [attachment]
    message.embeds[0].set_image(url="attachment://holka.jpg")

    cog._schedule_rating_edit(message.id, message, VoteSummary(2, 1))
    await _eventually(lambda: message.edit.await_count)

    message.edit.assert_awaited_once()
    assert set(message.edit.await_args.kwargs) == {"embed", "attachments"}
    assert message.edit.await_args.kwargs["attachments"] == [attachment]
    assert message.edit.await_args.kwargs["embed"].image.url == "attachment://holka.jpg"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_url", "attachments"),
    [
        (
            "https://images.example.test/poster.jpg",
            [_rating_attachment(filename="holka.jpg", content_type="image/jpeg")],
        ),
        (
            f"https://cdn.discordapp.com.example.test/attachments/{KANAL}/99/holka.jpg",
            [_rating_attachment(filename="holka.jpg", content_type="image/jpeg")],
        ),
        (
            f"https://cdn.discordapp.com/attachments/{KANAL}/98/holka.jpg",
            [_rating_attachment(filename="holka.jpg", content_type="image/jpeg")],
        ),
        (
            f"https://cdn.discordapp.com/attachments/{KANAL}/99/holka.jpg",
            [_rating_attachment(filename="other.jpg", content_type="image/jpeg")],
        ),
        (
            f"https://cdn.discordapp.com/attachments/{KANAL}/99/holka.jpg",
            [_rating_attachment(filename="holka.jpg", content_type="text/plain")],
        ),
        (
            f"https://cdn.discordapp.com/attachments/{KANAL}/99/holka.jpg",
            [
                SimpleNamespace(
                    id=99,
                    filename=None,
                    content_type="image/jpeg",
                    url=f"https://cdn.discordapp.com/attachments/{KANAL}/99/holka.jpg",
                    proxy_url=(f"https://media.discordapp.net/attachments/{KANAL}/99/holka.jpg"),
                )
            ],
        ),
        (
            "attachment://holka.jpg",
            [
                _rating_attachment(filename="holka.jpg", content_type="image/jpeg"),
                _rating_attachment(
                    attachment_id=100,
                    filename="holka.jpg",
                    content_type="image/jpeg",
                ),
            ],
        ),
    ],
    ids=(
        "external",
        "lookalike-host",
        "mismatched-path",
        "mismatched-filename",
        "mismatched-content-type",
        "missing-filename",
        "ambiguous",
    ),
)
async def test_nebezpecne_nebo_nejednoznacne_jpg_obrazky_nevazi_na_prilohu(image_url, attachments):
    cog = _cog(_FakeKanal(nsfw=True))
    message = _RatingMessage()
    message.attachments = attachments
    message.embeds[0].set_image(url=image_url)

    cog._schedule_rating_edit(message.id, message, VoteSummary(2, 1))
    await _eventually(lambda: message.edit.await_count)

    message.edit.assert_awaited_once()
    assert set(message.edit.await_args.kwargs) == {"embed"}
    assert message.edit.await_args.kwargs["embed"].image.url == image_url


@pytest.mark.asyncio
async def test_external_image_obnovi_pouze_embed():
    cog = _cog(_FakeKanal(nsfw=True))
    message = _RatingMessage()
    image_url = "https://images.example.test/poster.jpg"
    message.attachments = []
    message.embeds[0].set_image(url=image_url)

    cog._schedule_rating_edit(message.id, message, VoteSummary(0, 1))
    await _eventually(lambda: message.edit.await_count)

    message.edit.assert_awaited_once()
    assert set(message.edit.await_args.kwargs) == {"embed"}
    assert message.edit.await_args.kwargs["embed"].image.url == image_url


@pytest.mark.asyncio
async def test_transient_view_se_zastavi_kdyz_discord_edit_selhne(monkeypatch):
    class RaisingEditMessage:
        id = 556

        def __init__(self):
            self.embeds = _RatingMessage().embeds
            self.attachments = [_rating_attachment()]
            self.received_view = None
            self.received_kwargs = None

        async def edit(self, **kwargs):
            self.received_kwargs = kwargs
            self.received_view = kwargs.get("view")
            raise RuntimeError("discord edit failed")

    cog = _cog(_FakeKanal(nsfw=True))
    message = RaisingEditMessage()
    log_error = Mock()
    monkeypatch.setattr(modul.logger, "error", log_error)

    cog._schedule_rating_edit(message.id, message, VoteSummary(1, 0))
    await _eventually(lambda: message.received_kwargs is not None)

    assert set(message.received_kwargs) == {"view"}
    assert message.received_view is not None
    assert message.received_view.is_finished()
    log_error.assert_called_once()
    assert log_error.call_args.args[1] == message.id
    assert str(log_error.call_args.args[2]) == "discord edit failed"


@pytest.mark.asyncio
async def test_transient_view_se_zastavi_a_cancelled_error_se_propaguje():
    class CancellingEditMessage:
        id = 557

        def __init__(self):
            self.embeds = _RatingMessage().embeds
            self.attachments = [_rating_attachment()]
            self.received_view = None
            self.received_kwargs = None
            self.edit_started = asyncio.Event()
            self.edit_release = asyncio.Event()

        async def edit(self, **kwargs):
            self.received_kwargs = kwargs
            self.received_view = kwargs.get("view")
            self.edit_started.set()
            await self.edit_release.wait()

    cog = _cog(_FakeKanal(nsfw=True))
    message = CancellingEditMessage()

    cog._schedule_rating_edit(message.id, message, VoteSummary(1, 0))
    task = cog._rating_pending_edits[message.id]
    await message.edit_started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert set(message.received_kwargs) == {"view"}
    assert message.received_view is not None
    assert message.received_view.is_finished()


@pytest.mark.asyncio
async def test_transient_view_nezanecha_message_route_v_realnem_view_store():
    from discord.ui.view import ViewStore

    async def callback(_interaction, _vote):
        return None

    store = ViewStore(SimpleNamespace())
    global_view = Daily18RatingView(callback)
    store.add_view(global_view)

    class StoreEditMessage:
        id = 558

        def __init__(self):
            self.embeds = []
            self.attachments = [_rating_attachment()]
            self.received_view = None

        async def edit(self, **kwargs):
            assert set(kwargs) == {"view"}
            self.received_view = kwargs["view"]
            store.add_view(self.received_view, self.id)

    cog = _cog(_FakeKanal(nsfw=True))
    message = StoreEditMessage()

    cog._schedule_rating_edit(message.id, message, VoteSummary(4, 2))
    await _eventually(lambda: message.received_view is not None)

    assert message.received_view is not None
    assert message.received_view.is_finished()
    assert set(store._views) == {None}
    assert len(store._views[None]) == 2
    global_view.stop()


class _RatingInteraction:
    def __init__(
        self,
        *,
        user,
        message: _RatingMessage | None = None,
        guild_id: int | None = 1234,
        channel_id: int | None = KANAL,
        events: list[str] | None = None,
    ):
        self.user = user
        self.message = message
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
        self.response = _RatingResponse(events if events is not None else [])
        self.followup = _RatingFollowup()


def _rated_post(
    *,
    message_id: int = 555,
    guild_id: int = 1234,
    channel_id: int = KANAL,
    posted_at: datetime | None = None,
    summary: VoteSummary | None = None,
) -> Daily18Post:
    return Daily18Post(
        message_id=message_id,
        guild_id=guild_id,
        channel_id=channel_id,
        posted_at=posted_at or datetime(2026, 8, 11, 10, tzinfo=UTC),
        summary=summary or VoteSummary(0, 0),
    )


@pytest.mark.asyncio
async def test_cog_startup_registruje_jednu_persistentni_rating_view(monkeypatch):
    channel = _FakeKanal(nsfw=True)
    cog = _cog(channel)
    ensure = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "ensure_schema", ensure)
    monkeypatch.setattr(modul.database_service, "pool", object())
    _cleanup_loop = cog.submission_cleanup_loop
    monkeypatch.setattr(type(cog.smycka), "is_running", lambda _self: True)

    await cog.cog_load()

    ensure.assert_awaited_once()
    assert cog.bot.added_views == [cog._rating_view]
    assert isinstance(cog._rating_view, Daily18RatingView)


@pytest.mark.asyncio
async def test_cog_load_spusti_submission_cleanup_i_kdyz_scheduler_uz_bezi(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True))
    starts = []
    monkeypatch.setattr(Daily18Queries, "ensure_schema", AsyncMock())
    monkeypatch.setattr(modul.database_service, "pool", object())

    def is_running(loop):
        return loop is cog.smycka

    monkeypatch.setattr(type(cog.smycka), "is_running", is_running)
    monkeypatch.setattr(type(cog.smycka), "start", lambda loop: starts.append(loop))

    await cog.cog_load()

    assert starts == [cog.submission_cleanup_loop]


@pytest.mark.asyncio
async def test_realny_payload_ma_rating_view_a_ledger_scope_metadata(monkeypatch):
    channel = _FakeKanal(nsfw=True, message_id=777)
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs_with_fact)
    _conn, commit = _db(monkeypatch)

    assert await cog.posli(HOLKA, rucne=True) == "odesláno"

    sent_view = channel.poslano[0]["view"]
    assert isinstance(sent_view, Daily18RatingView)
    assert sent_view is not cog._rating_view
    assert sent_view.is_finished()
    assert (
        next(
            field.value for field in channel.poslano[0]["embed"].fields if field.name == "Hodnocení"
        )
        == "Zatím bez hlasů"
    )
    expected = {
        "guild_id": 1234,
        "channel_id": KANAL,
        "source_kind": "automatic",
        "query": "Solo Female",
        "tags": ("female", "solo"),
    }
    assert {key: commit.await_args.kwargs[key] for key in expected} == expected


@pytest.mark.asyncio
async def test_daily18_gif_send_payload_omits_embed_rating_and_labels_votes(monkeypatch):
    channel = _FakeKanal(nsfw=True, message_id=778)
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs_with_fact)
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock(return_value=b"mp4"))
    monkeypatch.setattr(cog.service, "video_na_gif", AsyncMock(return_value=b"gif"))
    _db(monkeypatch)

    assert await cog.posli(HOLKA, rucne=True) == "odesl\u00e1no"

    sent = channel.poslano[0]
    assert "Hodnocen\u00ed" not in [field.name for field in sent["embed"].fields]
    assert sent["file"].filename == "holka.gif"
    assert [item.label for item in sent["view"].children] == ["0", "0"]
    assert [item.custom_id for item in sent["view"].children] == [
        VOTE_UP_CUSTOM_ID,
        VOTE_DOWN_CUSTOM_ID,
    ]


@pytest.mark.asyncio
async def test_daily18_jpg_submission_rating_stays_in_embed_with_label_free_view(monkeypatch):
    channel = _FakeKanal(nsfw=True, message_id=779)
    cog = _cog(channel)

    async def prepared(*_args, **_kwargs):
        return modul.PreparedDailyPost(
            media_key="redgifs:Abc123",
            fact=None,
            diagnostics=SelectionDiagnostics(selected_id="Abc123"),
            redgifs=_media(),
            submission_attachment=b"validated-jpg",
            submission_attachment_filename="submission-Abc123.jpg",
        )

    monkeypatch.setattr(cog, "_priprav", prepared)
    _db(monkeypatch)

    assert await cog.posli(HOLKA, rucne=True) == "odesl\u00e1no"

    sent = channel.poslano[0]
    assert "Hodnocen\u00ed" in [field.name for field in sent["embed"].fields]
    assert sent["file"].filename == "submission-Abc123.jpg"
    assert [item.label for item in sent["view"].children] == [None, None]


@pytest.mark.asyncio
async def test_daily18_poster_rating_stays_in_embed_with_label_free_view(monkeypatch):
    channel = _FakeKanal(nsfw=True, message_id=780)
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs_with_fact)
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock(return_value=None))
    _db(monkeypatch)

    assert await cog.posli(HOLKA, rucne=True) == "odesl\u00e1no"

    sent = channel.poslano[0]
    assert "Hodnocen\u00ed" in [field.name for field in sent["embed"].fields]
    assert sent["embed"].image.url == _media().poster
    assert [item.label for item in sent["view"].children] == [None, None]


@pytest.mark.asyncio
async def test_send_views_nezanaseji_realny_discord_view_store_po_reloadu(monkeypatch):
    from discord.ui.view import ViewStore

    class StoreBot(_FakeBot):
        def __init__(self, channel):
            super().__init__(channel)
            self.store = ViewStore(SimpleNamespace())

        def add_view(self, view):
            self.store.add_view(view)

    class StoreChannel(_FakeKanal):
        def __init__(self):
            super().__init__(nsfw=True, message_id=7000)
            self.store = None

        async def send(self, **kwargs):
            self.message_id += 1
            message = await super().send(**kwargs)
            self.store.add_view(kwargs["view"], message.id)
            return message

    class RecordingCog(Daily18Cog):
        def __init__(self, bot, label):
            self.routed: list[tuple[str, int]] = []
            self.label = label
            super().__init__(bot)

        async def _handle_rating_vote(self, interaction, vote):
            self.routed.append((self.label, interaction.message.id))

    channel = StoreChannel()
    bot = StoreBot(channel)
    channel.store = bot.store
    monkeypatch.setattr(Daily18Queries, "ensure_schema", AsyncMock())
    monkeypatch.setattr(modul.database_service, "pool", object())

    old = RecordingCog(bot, "old")
    old.service.close = AsyncMock()
    monkeypatch.setattr(old.smycka, "is_running", lambda: True)
    monkeypatch.setattr(old, "_priprav", _prepared_redgifs_with_fact)
    _db(monkeypatch)
    await old.cog_load()
    await old.posli(HOLKA, rucne=True)
    await old.posli(HOLKA, rucne=True)

    assert set(bot.store._views) == {None}
    assert len(bot.store._views[None]) == 2
    await old.cog_unload()
    assert bot.store._views == {}

    new = RecordingCog(bot, "new")
    new.service.close = AsyncMock()
    monkeypatch.setattr(new.smycka, "is_running", lambda: True)
    await new.cog_load()
    assert set(bot.store._views) == {None}
    assert len(bot.store._views[None]) == 2

    for message_id in (7001, 7002):
        interaction = SimpleNamespace(message=SimpleNamespace(id=message_id), data={})
        bot.store.dispatch_view(2, VOTE_UP_CUSTOM_ID, interaction)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert old.routed == []
    assert new.routed == [("new", 7001), ("new", 7002)]
    await new.cog_unload()


@pytest.mark.asyncio
async def test_vote_deferuje_pred_db_a_scope_mismatch_neprovede_write(monkeypatch):
    events: list[str] = []
    cog = _cog(_FakeKanal(nsfw=True))
    monkeypatch.setattr(modul.discord, "Member", _RatingMember)
    monkeypatch.setattr(modul.database_service, "pool", object())

    async def read(_pool, _message_id):
        events.append("db")
        return _rated_post(guild_id=999)

    toggle = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "nacti_post", staticmethod(read))
    monkeypatch.setattr(Daily18Queries, "prepni_hlas", toggle)
    interaction = _RatingInteraction(
        user=_RatingMember(7, joined_at=datetime(2026, 8, 1, tzinfo=UTC)),
        message=_RatingMessage(),
        events=events,
    )

    await cog._handle_rating_vote(interaction, 1)

    assert events == ["defer", "db"]
    toggle.assert_not_awaited()
    assert "platné" in interaction.followup.messages[-1].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["bot", "dm"])
async def test_bot_a_dm_jsou_odmitnuti_bez_db(monkeypatch, kind):
    cog = _cog(_FakeKanal(nsfw=True))
    monkeypatch.setattr(modul.discord, "Member", _RatingMember)
    read = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "nacti_post", read)
    interaction = _RatingInteraction(
        user=_RatingMember(7, joined_at=datetime(2026, 8, 1, tzinfo=UTC), bot=kind == "bot"),
        message=_RatingMessage(),
        guild_id=None if kind == "dm" else 1234,
        channel_id=None if kind == "dm" else KANAL,
    )

    await cog._handle_rating_vote(interaction, 1)

    read.assert_not_awaited()
    assert interaction.followup.messages


@pytest.mark.asyncio
async def test_eligibility_cooldown_a_toggle_po_dvou_sekundach(monkeypatch):
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    monotonic = [100.0]
    cog = _cog(_FakeKanal(nsfw=True))
    cog._rating_clock = lambda: monotonic[0]
    cog._rating_now = lambda: now
    monkeypatch.setattr(modul.discord, "Member", _RatingMember)
    monkeypatch.setattr(modul.database_service, "pool", object())
    read = AsyncMock(return_value=_rated_post(summary=VoteSummary(1, 0)))
    toggle = AsyncMock(return_value=VoteSummary(1, 0))
    monkeypatch.setattr(Daily18Queries, "nacti_post", read)
    monkeypatch.setattr(Daily18Queries, "prepni_hlas", toggle)
    message = _RatingMessage()
    member = _RatingMember(7, joined_at=now - timedelta(days=7))

    await cog._handle_rating_vote(_RatingInteraction(user=member, message=message), 1)
    await cog._handle_rating_vote(_RatingInteraction(user=member, message=message), 1)
    assert toggle.await_count == 1
    assert toggle.await_args.kwargs["eligible"] is True

    monotonic[0] += 2.0
    await cog._handle_rating_vote(_RatingInteraction(user=member, message=message), 1)
    assert toggle.await_count == 2
    await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_rating_registry_prubezne_uvolni_tisice_starych_klicu():
    cog = _cog(_FakeKanal(nsfw=True))

    for identifier in range(2_000):
        assert cog._consume_rating_cooldown(identifier, identifier, now=100.0) is False
        async with cog._rating_lock(identifier):
            pass

    assert len(cog._rating_cooldowns) == 2_000
    assert cog._rating_locks == {}

    assert cog._consume_rating_cooldown(9_999, 9_999, now=3_700.0) is False
    assert cog._rating_cooldowns == {(9_999, 9_999): 3_700.0}


@pytest.mark.asyncio
async def test_unload_zavre_nove_hlasy_a_vyprazdni_registry_az_po_inflight(monkeypatch):
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    toggle_started = asyncio.Event()
    toggle_release = asyncio.Event()
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service.close = AsyncMock()
    cog._rating_now = lambda: now
    monkeypatch.setattr(modul.discord, "Member", _RatingMember)
    monkeypatch.setattr(modul.database_service, "pool", object())
    read = AsyncMock(return_value=_rated_post(summary=VoteSummary(1, 0)))

    async def toggle(*_args, **_kwargs):
        toggle_started.set()
        await toggle_release.wait()
        return VoteSummary(1, 0)

    monkeypatch.setattr(Daily18Queries, "nacti_post", read)
    monkeypatch.setattr(Daily18Queries, "prepni_hlas", staticmethod(toggle))
    first = _RatingInteraction(
        user=_RatingMember(1, joined_at=now - timedelta(days=100)),
        message=_RatingMessage(8001),
    )
    first_task = asyncio.create_task(cog._handle_rating_vote(first, 1))
    await toggle_started.wait()

    unload = asyncio.create_task(cog.cog_unload())
    await asyncio.sleep(0)
    assert cog._rating_view.is_finished()
    assert unload.done() is False
    cog.service.close.assert_not_awaited()

    rejected = _RatingInteraction(
        user=_RatingMember(2, joined_at=now - timedelta(days=100)),
        message=_RatingMessage(8002),
    )
    await cog._handle_rating_vote(rejected, 1)
    assert len(read.await_args_list) == 1
    assert rejected.followup.messages

    toggle_release.set()
    await asyncio.gather(first_task, unload)

    assert cog._rating_locks == {}
    assert cog._rating_cooldowns == {}
    assert cog._rating_dirty == {}
    assert cog._rating_pending_edits == {}
    assert cog._inflight_rating_votes == set()
    cog.service.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_soubezne_hlasy_serializuje_message_lock_a_edit_se_slouci(monkeypatch):
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    active = 0
    max_active = 0
    cog = _cog(_FakeKanal(nsfw=True))
    cog._rating_now = lambda: now
    monkeypatch.setattr(modul.discord, "Member", _RatingMember)
    monkeypatch.setattr(modul.database_service, "pool", object())
    read = AsyncMock(return_value=_rated_post(summary=VoteSummary(2, 0)))

    async def toggle(*_args, **_kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return VoteSummary(1, 0)

    monkeypatch.setattr(Daily18Queries, "nacti_post", read)
    monkeypatch.setattr(Daily18Queries, "prepni_hlas", staticmethod(toggle))
    message = _RatingMessage()
    interactions = [
        _RatingInteraction(
            user=_RatingMember(user_id, joined_at=now - timedelta(days=10)),
            message=message,
        )
        for user_id in (1, 2)
    ]

    await asyncio.gather(*(cog._handle_rating_vote(interaction, 1) for interaction in interactions))
    await asyncio.sleep(0.1)

    assert max_active == 1
    message.edit.assert_awaited_once()
    assert set(message.edit.await_args.kwargs) == {"embed"}
    edited = message.edit.await_args.kwargs["embed"]
    assert next(field.value for field in edited.fields if field.name == "Hodnocení") == (
        "👍 2 · 👎 0 · 100 %"
    )
    assert edited.image.url == "attachment://holka.gif"
    assert message.attachments == [SimpleNamespace(id=99)]


@pytest.mark.asyncio
async def test_stary_post_needituje_ani_neobnovi_identitu(monkeypatch):
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    cog = _cog(_FakeKanal(nsfw=True))
    cog._rating_now = lambda: now
    monkeypatch.setattr(modul.discord, "Member", _RatingMember)
    monkeypatch.setattr(modul.database_service, "pool", object())
    old = _rated_post(posted_at=now - timedelta(days=90), summary=VoteSummary(8, 3))
    read = AsyncMock(return_value=old)
    toggle = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "nacti_post", read)
    monkeypatch.setattr(Daily18Queries, "prepni_hlas", toggle)
    message = _RatingMessage()

    interaction = _RatingInteraction(
        user=_RatingMember(1, joined_at=now - timedelta(days=100)),
        message=message,
    )
    await cog._handle_rating_vote(interaction, 1)

    toggle.assert_not_awaited()
    message.edit.assert_not_awaited()
    assert "uzav" in interaction.followup.messages[-1].lower()


@pytest.mark.asyncio
async def test_neznamy_post_a_db_error_jsou_safe_bez_fake_count(monkeypatch):
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    cog = _cog(_FakeKanal(nsfw=True))
    cog._rating_now = lambda: now
    monkeypatch.setattr(modul.discord, "Member", _RatingMember)
    monkeypatch.setattr(modul.database_service, "pool", object())
    read = AsyncMock(side_effect=[None, _rated_post(), _rated_post()])
    toggle = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(Daily18Queries, "nacti_post", read)
    monkeypatch.setattr(Daily18Queries, "prepni_hlas", toggle)
    message = _RatingMessage()
    user = _RatingMember(1, joined_at=now - timedelta(days=100))

    unknown = _RatingInteraction(user=user, message=message)
    await cog._handle_rating_vote(unknown, 1)
    assert "platn" in unknown.followup.messages[-1].lower()
    toggle.assert_not_awaited()

    cog._rating_clock = lambda: 10.0
    failed = _RatingInteraction(user=user, message=message)
    await cog._handle_rating_vote(failed, 1)
    assert "dostup" in failed.followup.messages[-1].lower()
    message.edit.assert_not_awaited()


@pytest.mark.asyncio
async def test_edit_failure_nevraci_db_hlas_a_dalsi_refresh_zustava_mozny(monkeypatch):
    now = datetime(2026, 8, 11, 12, tzinfo=UTC)
    cog = _cog(_FakeKanal(nsfw=True))
    cog._rating_now = lambda: now
    monkeypatch.setattr(modul.discord, "Member", _RatingMember)
    monkeypatch.setattr(modul.database_service, "pool", object())
    read = AsyncMock(return_value=_rated_post(summary=VoteSummary(1, 0)))
    toggle = AsyncMock(return_value=VoteSummary(1, 0))
    monkeypatch.setattr(Daily18Queries, "nacti_post", read)
    monkeypatch.setattr(Daily18Queries, "prepni_hlas", toggle)
    message = _RatingMessage()
    message.edit.side_effect = discord.HTTPException(
        SimpleNamespace(status=500, reason="test"), "edit failed"
    )
    interaction = _RatingInteraction(
        user=_RatingMember(1, joined_at=now - timedelta(days=100)),
        message=message,
    )

    await cog._handle_rating_vote(interaction, 1)
    await asyncio.sleep(0.1)

    toggle.assert_awaited_once()
    assert read.await_count == 2
    assert interaction.followup.messages[-1] == "Hlas byl uložen."
    assert 555 not in cog._rating_pending_edits


@pytest.mark.asyncio
async def test_vote_retence_se_v_scheduleru_spusti_jednou_za_den(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True))
    cleanup_seen = AsyncMock(return_value=0)
    monkeypatch.setattr(modul, "_krmiva", lambda: [])
    monkeypatch.setattr(Daily18Queries, "uklid", cleanup_seen)

    await cog.smycka.coro(cog)
    await cog.smycka.coro(cog)

    assert cleanup_seen.await_count == 2


@pytest.mark.asyncio
async def test_submit_overi_presny_nsfw_kanal_pred_sitovou_validaci(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True, channel_id=999))
    interaction = _FakeInteraction(channel_id=999)
    over = AsyncMock(return_value=_validated_submission())
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])
    monkeypatch.setattr(cog.service, "over_navrh", over)

    await cog.submit.callback(
        cog,
        interaction,
        app_commands.Choice(name="holka", value="holka"),
        "https://www.redgifs.com/watch/Abc123",
        None,
    )

    assert interaction.deferred_ephemeral is True
    assert "cílovém 18+ kanálu" in interaction.last_ephemeral
    over.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_uklada_jen_live_overeny_kanonicky_navrh(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])
    submit_conn = object()

    @asynccontextmanager
    async def acquire():
        yield submit_conn

    pool = SimpleNamespace(acquire=acquire)
    monkeypatch.setattr(modul.database_service, "pool", pool)
    monkeypatch.setattr(cog.service, "over_navrh", AsyncMock(return_value=_validated_submission()))
    create = AsyncMock(
        return_value=SubmissionCreateResult(SubmissionCreateStatus.CREATED, submission_id=91)
    )
    seen = AsyncMock(return_value=set())
    monkeypatch.setattr(Daily18Queries, "videne_globalne", seen)
    monkeypatch.setattr(Daily18Queries, "vytvor_navrh", create)

    await cog.submit.callback(
        cog,
        interaction,
        app_commands.Choice(name="holka", value="holka"),
        "https://www.redgifs.com/watch/Abc123?ignored=1",
        "  poznámka  ",
    )

    assert "#91" in interaction.last_ephemeral
    assert "holka" in interaction.last_ephemeral
    assert "\u010dek\u00e1" in interaction.last_ephemeral
    assert "https://" not in interaction.last_ephemeral
    assert seen.await_args.args[0] is submit_conn
    assert (
        create.await_args.kwargs["source"].canonical_url == "https://www.redgifs.com/watch/Abc123"
    )
    assert create.await_args.kwargs["note"] == "poznámka"


@pytest.mark.asyncio
async def test_submit_anime_cte_feedove_videne_pred_sitovou_validaci(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    monkeypatch.setattr(modul, "_krmiva", lambda: [ANIME])
    conn = object()

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(modul.database_service, "pool", SimpleNamespace(acquire=acquire))
    source = SubmissionSource("anime", "danbooru", "123", "https://danbooru.donmai.us/posts/123")
    validation = SubmissionValidation(
        ValidatedSubmission(source=source, media_key="danbooru:123", tags=("solo",), anime={}),
        None,
    )
    monkeypatch.setattr(cog.service, "over_navrh", AsyncMock(return_value=validation))
    seen_feed = AsyncMock(return_value={"danbooru:old"})
    monkeypatch.setattr(Daily18Queries, "videne_pro_feed", seen_feed)
    monkeypatch.setattr(
        Daily18Queries,
        "vytvor_navrh",
        AsyncMock(return_value=SubmissionCreateResult(SubmissionCreateStatus.CREATED, 92)),
    )

    await cog.submit.callback(
        cog,
        interaction,
        app_commands.Choice(name="anime", value="anime"),
        "https://danbooru.donmai.us/posts/123",
        None,
    )

    assert seen_feed.await_args.args == (conn, "anime")


@pytest.mark.asyncio
async def test_submit_po_sitovem_await_znovu_cte_videne_a_fail_closed(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])
    conn = object()

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(modul.database_service, "pool", SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(cog.service, "over_navrh", AsyncMock(return_value=_validated_submission()))
    seen = AsyncMock(side_effect=[set(), {"redgifs:Abc123"}])
    create = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "videne_globalne", seen)
    monkeypatch.setattr(Daily18Queries, "vytvor_navrh", create)

    await cog.submit.callback(
        cog,
        interaction,
        app_commands.Choice(name="holka", value="holka"),
        "https://www.redgifs.com/watch/Abc123",
        None,
    )

    assert seen.await_count == 2
    create.assert_not_awaited()
    assert "už byl použit" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_submit_po_sitovem_await_znovu_overi_nsfw_pred_enqueue(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL, nsfw_sequence=[True, False])
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])
    conn = object()

    @asynccontextmanager
    async def acquire():
        yield conn

    monkeypatch.setattr(modul.database_service, "pool", SimpleNamespace(acquire=acquire))
    monkeypatch.setattr(cog.service, "over_navrh", AsyncMock(return_value=_validated_submission()))
    monkeypatch.setattr(Daily18Queries, "videne_globalne", AsyncMock(return_value=set()))
    create = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "vytvor_navrh", create)

    await cog.submit.callback(
        cog,
        interaction,
        app_commands.Choice(name="holka", value="holka"),
        "https://www.redgifs.com/watch/Abc123",
        None,
    )

    create.assert_not_awaited()
    assert "cílovém 18+ kanálu" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_explicitni_queue_post_revaliduje_a_atomicky_propoji_submittera(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL, message_id=1001)
    cog = _cog(channel)
    _conn, commit = _db(monkeypatch)
    record = _submission_record()
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=record))
    monkeypatch.setattr(cog.service, "over_navrh", AsyncMock(return_value=_validated_submission()))
    monkeypatch.setattr(cog.service, "fakt", AsyncMock(return_value=None))
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock(return_value=None))

    result = await cog.posli(HOLKA, rucne=True, source=QueueSource.QUEUE)

    assert result == "odesláno"
    assert commit.await_args.kwargs["source_kind"] == "submission"
    assert commit.await_args.kwargs["query"] is None
    assert commit.await_args.kwargs["submission_id"] == 91
    assert commit.await_args.kwargs["submitter_id"] == 5678


@pytest.mark.asyncio
async def test_queue_post_posle_presne_validovane_bytes_bez_druheho_downloadu(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL, message_id=1002)
    cog = _cog(channel)
    _conn, _commit = _db(monkeypatch)
    record = _submission_record()
    source = record.source
    validation = SubmissionValidation(
        ValidatedSubmission(
            source=source,
            media_key="redgifs:Abc123",
            tags=("female", "solo"),
            redgifs=_media(),
            attachment=b"already-rendered-gif",
            attachment_filename="submission-91.gif",
        ),
        None,
    )
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=record))
    monkeypatch.setattr(cog.service, "over_navrh", AsyncMock(return_value=validation))
    monkeypatch.setattr(cog.service, "fakt", AsyncMock(return_value=None))
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock())
    monkeypatch.setattr(cog.service, "video_na_gif", AsyncMock())

    assert await cog.posli(HOLKA, rucne=True, source=QueueSource.QUEUE) == "odesláno"

    payload = channel.poslano[0]
    assert payload["file"].filename == "submission-91.gif"
    assert payload["embed"].image.url == "attachment://submission-91.gif"
    cog.service.stahni_redgifs.assert_not_awaited()
    cog.service.video_na_gif.assert_not_awaited()


@pytest.mark.asyncio
async def test_pouzity_navrh_posle_stručne_dm_az_po_release_post_locku(monkeypatch):
    events: list[str] = []
    channel = _FakeKanal(nsfw=True, channel_id=KANAL, message_id=1003, events=events)
    cog = _cog(channel)
    _db(monkeypatch, events=events)
    record = _submission_record()
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=record))
    monkeypatch.setattr(cog.service, "over_navrh", AsyncMock(return_value=_validated_submission()))
    monkeypatch.setattr(cog.service, "fakt", AsyncMock(return_value=None))
    dm_calls = []

    async def send_dm(content, **kwargs):
        dm_calls.append((content, kwargs))
        events.append("dm")

    cog.bot.get_user = lambda _id: SimpleNamespace(send=send_dm)

    assert await cog.posli(HOLKA, rucne=True, source=QueueSource.QUEUE) == "odesláno"
    assert events.index("advisory_release") < events.index("dm")
    assert "#91" in dm_calls[0][0]
    assert "https://" not in dm_calls[0][0]
    assert isinstance(dm_calls[0][1]["allowed_mentions"], discord.AllowedMentions)


@pytest.mark.asyncio
async def test_neuspesny_submission_commit_submittera_neinformuje(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL, message_id=1004)
    cog = _cog(channel)
    _db(monkeypatch, commit=AsyncMock(side_effect=RuntimeError("commit")))
    record = _submission_record()
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=record))
    monkeypatch.setattr(cog.service, "over_navrh", AsyncMock(return_value=_validated_submission()))
    monkeypatch.setattr(cog.service, "fakt", AsyncMock(return_value=None))
    user = SimpleNamespace(send=AsyncMock())
    cog.bot.get_user = lambda _id: user

    assert "DB commit selhal" in await cog.posli(HOLKA, rucne=True, source=QueueSource.QUEUE)
    user.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_queue_po_await_znovu_overi_manage_guild_scope_a_neukaze_media(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])

    async def pending(*_args, **_kwargs):
        interaction.permissions.manage_guild = False
        return [_submission_record()]

    monkeypatch.setattr(Daily18Queries, "cekajici_navrhy", pending)
    monkeypatch.setattr(modul.database_service, "pool", object())

    await cog.queue.callback(cog, interaction, 1)

    assert "cílovém 18+ kanálu" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_queue_ukazuje_bounded_cely_zaznam_bez_mentions_a_embedu(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    record = replace(_submission_record(), note="@everyone " + "x" * 3000)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])
    monkeypatch.setattr(Daily18Queries, "cekajici_navrhy", AsyncMock(return_value=[record]))
    monkeypatch.setattr(modul.database_service, "pool", object())

    await cog.queue.callback(cog, interaction, 1)

    assert len(interaction.last_ephemeral) < 1900
    assert "#91" not in interaction.last_ephemeral  # whole oversized entry is omitted, never sliced
    kwargs = interaction.followup_kwargs[-1]
    assert kwargs["suppress_embeds"] is True
    assert isinstance(kwargs["allowed_mentions"], discord.AllowedMentions)


@pytest.mark.asyncio
async def test_review_po_await_znovu_overi_scope_pred_podminenym_rozhodnutim(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    interaction = _FakeInteraction(channel_id=KANAL)
    monkeypatch.setattr(modul, "_krmiva", lambda: [HOLKA])

    async def read(*_args, **_kwargs):
        interaction.channel_id = KANAL + 99
        return _submission_record()

    decide = AsyncMock(return_value=_submission_record(status=SubmissionStatus.APPROVED))
    monkeypatch.setattr(Daily18Queries, "nacti_navrh", read)
    monkeypatch.setattr(Daily18Queries, "rozhodni_navrh", decide)
    monkeypatch.setattr(modul.database_service, "pool", object())

    await cog.review.callback(
        cog, interaction, 91, app_commands.Choice(name="approve", value="approve"), None
    )

    decide.assert_not_awaited()
    assert "cílového 18+ kanálu" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_schedule_po_queue_pokusi_auto_a_nepouzije_dalsi_queue(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    _conn, _commit = _db(monkeypatch)
    monkeypatch.setattr(
        Daily18Queries, "posledni_source", AsyncMock(return_value=QueueSource.QUEUE)
    )
    approved = AsyncMock(return_value=_submission_record())
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", approved)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock(return_value=None))

    assert await cog.posli(HOLKA) == "odesláno"
    approved.assert_awaited_once()
    assert not hasattr(cog.service.over_navrh, "await_count")


@pytest.mark.asyncio
async def test_schedule_zachrani_redgifs_selhani_platnym_schvalenym_navrhem(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    _conn, commit = _db(monkeypatch)
    approved = AsyncMock(return_value=_submission_record())
    automatic_diagnostics = SelectionDiagnostics()
    automatic_diagnostics.reject("api_failure")
    unusable = modul.PreparedDailyPost(
        media_key=None,
        fact=None,
        diagnostics=automatic_diagnostics,
    )
    queue_prepared = replace(
        await _prepared_redgifs(),
        submission_attachment=b"rescue-validated-bytes",
        submission_attachment_filename="rescue-validated.gif",
    )
    queue_record = _submission_record()
    monkeypatch.setattr(
        Daily18Queries, "posledni_source", AsyncMock(return_value=QueueSource.QUEUE)
    )
    monkeypatch.setattr(Daily18Queries, "dalsi_schvaleny", approved)
    monkeypatch.setattr(cog, "_priprav", AsyncMock(return_value=unusable))
    validated_queue = AsyncMock(return_value=(queue_prepared, queue_record))
    monkeypatch.setattr(cog, "_dalsi_platny_navrh", validated_queue)
    monkeypatch.setattr(cog.service, "stahni_redgifs", AsyncMock())
    monkeypatch.setattr(cog.service, "video_na_gif", AsyncMock())

    assert await cog.posli(HOLKA) == "odesláno"

    approved.assert_awaited_once()
    validated_queue.assert_awaited_once()
    commit.assert_awaited_once()
    assert len(channel.poslano) == 1
    assert channel.poslano[0]["file"].filename == "rescue-validated.gif"
    assert channel.poslano[0]["file"].fp.getvalue() == b"rescue-validated-bytes"
    cog.service.stahni_redgifs.assert_not_awaited()
    cog.service.video_na_gif.assert_not_awaited()
    assert commit.await_args.kwargs["source_kind"] == "submission"
    assert cog._last_diagnostics["holka"] is automatic_diagnostics


@pytest.mark.asyncio
async def test_manual_automatic_post_nezachranuje_selhani_frontou(monkeypatch):
    channel = _FakeKanal(nsfw=True, channel_id=KANAL)
    cog = _cog(channel)
    _db(monkeypatch)
    unusable = modul.PreparedDailyPost(
        media_key=None, fact=None, diagnostics=SelectionDiagnostics()
    )
    monkeypatch.setattr(
        Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=_submission_record())
    )
    monkeypatch.setattr(cog, "_priprav", AsyncMock(return_value=unusable))
    validated_queue = AsyncMock(return_value=(await _prepared_redgifs(), _submission_record()))
    monkeypatch.setattr(cog, "_dalsi_platny_navrh", validated_queue)

    assert (
        await cog.posli(HOLKA, rucne=True, source=QueueSource.AUTO)
        == "zdroj nevrátil nic použitelného"
    )

    validated_queue.assert_not_awaited()
    assert channel.poslano == []


@pytest.mark.asyncio
async def test_schedule_po_neplatne_queue_a_neuspesnem_automatu_neprohledava_frontu_podruhe(
    monkeypatch,
):
    cog = _cog(_FakeKanal(nsfw=True, channel_id=KANAL))
    _db(monkeypatch)
    monkeypatch.setattr(Daily18Queries, "posledni_source", AsyncMock(return_value=QueueSource.AUTO))
    monkeypatch.setattr(
        Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=_submission_record())
    )
    first_queue_attempt = AsyncMock(return_value=(None, None))
    monkeypatch.setattr(cog, "_dalsi_platny_navrh", first_queue_attempt)
    monkeypatch.setattr(
        cog,
        "_priprav",
        AsyncMock(return_value=modul.PreparedDailyPost(None, None, SelectionDiagnostics())),
    )

    assert await cog.posli(HOLKA) == "zdroj nevrátil nic použitelného"

    first_queue_attempt.assert_awaited_once()


@pytest.mark.asyncio
async def test_schedule_po_neuspesnem_automatu_prohleda_frontu_prave_jednou(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True, channel_id=KANAL))
    _db(monkeypatch)
    monkeypatch.setattr(
        Daily18Queries, "posledni_source", AsyncMock(return_value=QueueSource.QUEUE)
    )
    monkeypatch.setattr(
        Daily18Queries, "dalsi_schvaleny", AsyncMock(return_value=_submission_record())
    )
    monkeypatch.setattr(
        cog,
        "_priprav",
        AsyncMock(return_value=modul.PreparedDailyPost(None, None, SelectionDiagnostics())),
    )
    rescue_attempt = AsyncMock(return_value=(None, None))
    monkeypatch.setattr(cog, "_dalsi_platny_navrh", rescue_attempt)

    assert await cog.posli(HOLKA) == "zdroj nevrátil nic použitelného"

    rescue_attempt.assert_awaited_once()


@pytest.mark.asyncio
async def test_submission_cleanup_loop_ma_vlastni_lock_a_agreguje_retenci(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True, channel_id=KANAL))
    monkeypatch.setattr(modul.database_service, "pool", object())
    entered = []

    @asynccontextmanager
    async def acquire(pool):
        assert pool is modul.database_service.pool
        entered.append(True)
        yield object()

    monkeypatch.setattr(
        Daily18Queries, "submission_cleanup_lock", staticmethod(acquire), raising=False
    )
    monkeypatch.setattr(Daily18Queries, "uklid_retenci", AsyncMock(return_value=2))
    monkeypatch.setattr(
        Daily18Queries,
        "anonymizuj_navrhy",
        AsyncMock(return_value=SubmissionRetentionResult(expired_pending=1, anonymized_used=3)),
    )

    await cog.submission_cleanup_loop.coro(cog)

    assert entered == [True]
