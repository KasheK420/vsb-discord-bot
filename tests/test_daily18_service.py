# tests/test_daily18_service.py
#
# Video download for the daily post.
#
# Written because of a bug that looked like success: the `aiohttp` method
# `content.read(n)` returns **up to** n bytes, not exactly n — it returns whatever
# is in the buffer at the moment. So only 20 kB of a nineteen-megabyte video
# arrived, the function reported done and Discord got a truncated file. Nothing
# crashed, it just would not play.
from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager
from datetime import date
from random import Random
from unittest.mock import AsyncMock

import aiohttp
import pytest

import bot.services.daily18_service as modul
from bot.services.daily18_service import Daily18Service
from bot.utils.daily18_facts import DailyFact
from bot.utils.daily18_redgifs import REDGIFS_POLICIES
from bot.utils.daily18_submissions import SubmissionSource


class _FakeContent:
    """A response body that arrives in small chunks — like a real network."""

    def __init__(self, data: bytes, kus: int = 1024):
        self._data = data
        self._kus = kus

    async def iter_chunked(self, _n):
        for i in range(0, len(self._data), self._kus):
            yield self._data[i : i + self._kus]

    async def read(self, n=-1):
        """Deliberately returns only the first chunk — exactly as aiohttp does."""
        return self._data[: self._kus]


class _FakeOdpoved:
    def __init__(self, data: bytes, status: int = 200, *, headers=None):
        self.status = status
        self.content = _FakeContent(data)
        self.headers = headers or {
            "Content-Length": str(len(data)),
            "Content-Type": "video/mp4",
        }

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False


class _FakeSession:
    def __init__(self, data: bytes, status: int = 200):
        self._data = data
        self._status = status

    def head(self, _url):
        return _FakeOdpoved(self._data, self._status)

    def get(self, _url, **_kwargs):
        return _FakeOdpoved(self._data, self._status)


def _sluzba(data: bytes, status: int = 200) -> Daily18Service:
    s = Daily18Service()

    async def _sess():
        return _FakeSession(data, status)

    s._sess = _sess
    return s


def _p(**kw):
    base = {
        "video": "https://media.redgifs.com/A.mp4",
        "video_sd": "https://media.redgifs.com/A-mobile.mp4",
    }
    base.update(kw)
    return base


def _gif(*tags: str, **overrides):
    value = {
        "id": "Abc123",
        "verified": True,
        "published": True,
        "userName": "verified_creator",
        "tags": list(tags),
        "duration": 12,
        "urls": {
            "hd": "https://media.redgifs.com/Abc123.mp4",
            "sd": "https://media.redgifs.com/Abc123-mobile.mp4",
            "poster": "https://media.redgifs.com/Abc123-poster.jpg",
        },
    }
    value.update(overrides)
    return value


class _FakeRedgifsResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def json(self):
        return self._payload


class _FakeRedgifsSession:
    def __init__(self, calls, pages, status=200):
        self._calls = calls
        self._pages = pages
        self._status = status

    def get(self, url, *, params=None, headers=None):
        if url.endswith("/auth/temporary"):
            return _FakeRedgifsResponse({"token": "temporary-token"})
        self._calls.append(params)
        return _FakeRedgifsResponse({"gifs": self._pages.get(params["tags"], [])}, self._status)


def _fake_redgifs_session(calls, pages):
    async def _sess():
        return _FakeRedgifsSession(calls, pages)

    return _sess


def _service_with_status(status):
    service = Daily18Service()

    async def _sess():
        return _FakeRedgifsSession([], {}, status)

    service._sess = _sess
    return service


class _FakeJsonResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def json(self):
        return self._payload


class _FakeJsonSession:
    def __init__(self, payload, status=200):
        self._payload = payload
        self._status = status
        self.urls = []
        self.headers = []

    def get(self, url, *, headers=None):
        self.urls.append(url)
        self.headers.append(headers)
        return _FakeJsonResponse(self._payload, self._status)


def _event(
    text,
    title="Zatmění Slunce",
    url="https://cs.wikipedia.org/wiki/Zatmění_Slunce",
    year=1999,
):
    return {
        "year": year,
        "text": text,
        "pages": [{"title": title, "content_urls": {"desktop": {"page": url}}}],
    }


def _service_with_fact_status(status):
    service = Daily18Service()

    async def _sess():
        return _FakeJsonSession({}, status)

    service._sess = _sess
    return service


class _MalformedTokenSession:
    def __init__(self, payload):
        self._payload = payload
        self.calls = []

    def get(self, url, *, params=None, headers=None):
        self.calls.append(url)
        return _FakeRedgifsResponse(self._payload)


def _service_with_malformed_token(payload):
    service = Daily18Service()
    session = _MalformedTokenSession(payload)

    async def _sess():
        return session

    service._sess = _sess
    return service, session


@pytest.mark.asyncio
async def test_redgifs_zkusi_dalsi_pravidlo_ale_ne_trending():
    service = Daily18Service()
    calls = []
    service._sess = _fake_redgifs_session(
        calls,
        {
            "Solo Female": [_gif("Teen", "Solo", "Female")],
            "Natural Tits": [_gif("Natural Tits", id="GoodOne")],
        },
    )

    media, diag = await service.redgifs_video(
        policy=REDGIFS_POLICIES["holka"], global_seen=set(), rng=Random(7)
    )

    assert media is not None and media.id == "GoodOne"
    holka_queries = {rule.query for rule in REDGIFS_POLICIES["holka"].rules}
    assert {call["tags"] for call in calls} <= holka_queries
    assert all(call["type"] == "g" for call in calls)
    assert all(
        call["order"] == "trending" and call["count"] == "80" and call["page"] in {"1", "2", "3"}
        for call in calls
    )
    first_query = calls[0]["tags"]
    first_query_calls = []
    for call in calls:
        if call["tags"] != first_query:
            break
        first_query_calls.append(call)
    assert first_query in holka_queries
    assert len(first_query_calls) == 3
    assert sorted(call["page"] for call in first_query_calls) == ["1", "2", "3"]
    assert all(call["tags"] == first_query for call in first_query_calls)
    assert all(call["order"] == "trending" and call["count"] == "80" for call in first_query_calls)
    assert diag.rejected["unsafe_age"] == 1


@pytest.mark.asyncio
async def test_redgifs_429_skonci_bez_nepresneho_fallbacku():
    service = _service_with_status(429)

    media, diag = await service.redgifs_video(
        policy=REDGIFS_POLICIES["holka"], global_seen=set(), rng=Random(1)
    )

    assert media is None
    assert diag.rejected["http_429"] >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], "temporary-token"])
async def test_redgifs_neplatny_json_temporary_tokenu_skonci_bez_site(payload):
    service, session = _service_with_malformed_token(payload)

    media, diagnostics = await service.redgifs_video(
        policy=REDGIFS_POLICIES["holka"], global_seen=set(), rng=Random(1)
    )

    assert media is None
    assert diagnostics.rejected == {"token_failure": 1}
    assert session.calls == ["https://api.redgifs.com/v2/auth/temporary"]


# --------------------------------------------------------------------------- #
# Fun fact from Wikimedia
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_fakt_pouzije_prazske_datum_a_vrati_typed_source():
    """Wrong date endpoint or a raw string would leave the daily post unverifiable."""
    service = Daily18Service()
    session = _FakeJsonSession(
        {"events": [_event("Nastalo úplné zatmění Slunce.", title="Zatmění Slunce")]}
    )

    async def _sess():
        return session

    service._sess = _sess
    fact = await service.fakt(set(), Random(1), today=date(2026, 8, 11))

    assert session.urls == ["https://cs.wikipedia.org/api/rest_v1/feed/onthisday/events/08/11"]
    assert session.headers[0] and session.headers[0]["User-Agent"]
    assert isinstance(fact, DailyFact)
    assert fact.source_url.startswith("https://cs.wikipedia.org/wiki/")


@pytest.mark.asyncio
async def test_fakt_pri_vypadku_nema_uselessfacts_fallback():
    """A failed Wikimedia call must hide the optional fact instead of swapping sources."""
    service = _service_with_fact_status(503)

    assert await service.fakt(set(), Random(1), today=date(2026, 8, 11)) is None


@pytest.mark.asyncio
async def test_fakt_pri_neplatnem_jsonu_skonci_bez_fallbacku():
    """A malformed upstream body must not reach presentation as an unverified fact."""
    service = Daily18Service()
    session = _FakeJsonSession([])

    async def _sess():
        return session

    service._sess = _sess

    assert await service.fakt(set(), Random(1), today=date(2026, 8, 11)) is None


@pytest.mark.asyncio
async def test_fakt_transport_vyjimka_nema_fallback():
    """A connection failure before a response context is optional, never a source swap."""
    service = Daily18Service()

    class FailingSession:
        def get(self, *_args, **_kwargs):
            return _RaisingContext(aiohttp.ClientConnectionError("offline"))

    async def _sess():
        return FailingSession()

    service._sess = _sess

    assert await service.fakt(set(), Random(1), today=date(2026, 8, 11)) is None


@pytest.mark.asyncio
async def test_fakt_json_vyjimka_nema_fallback():
    """A parser failure inside an entered HTTP response must be caught separately."""
    service = Daily18Service()

    class InvalidJsonResponse(_FakeJsonResponse):
        async def json(self):
            raise ValueError("bad JSON")

    class InvalidJsonSession:
        def get(self, *_args, **_kwargs):
            return InvalidJsonResponse({})

    async def _sess():
        return InvalidJsonSession()

    service._sess = _sess

    assert await service.fakt(set(), Random(1), today=date(2026, 8, 11)) is None


class _DownloadSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            return _RaisingContext(response)
        return response


class _RaisingContext:
    def __init__(self, error):
        self.error = error

    async def __aenter__(self):
        raise self.error

    async def __aexit__(self, *_args):
        return False


def _download_service(session, *, allowed_urls=None):
    service = Daily18Service()
    service.download_urls = []
    service.download_timeouts = []

    @asynccontextmanager
    async def _redgifs_session(url, timeout):
        service.download_urls.append(url)
        service.download_timeouts.append(timeout)
        if allowed_urls is not None and url not in allowed_urls:
            yield None
            return
        yield session

    service._redgifs_session = _redgifs_session
    return service


def _submission_download_service(session, *, allowed_urls=None):
    service = Daily18Service()
    service.download_urls = []
    service.download_timeouts = []

    @asynccontextmanager
    async def _submission_session(url, source_kind, timeout):
        assert source_kind == "danbooru"
        service.download_urls.append(url)
        service.download_timeouts.append(timeout)
        if allowed_urls is not None and url not in allowed_urls:
            yield None
            return
        yield session

    service._submission_session = _submission_session
    return service


def _actual_submission_http(monkeypatch, responses):
    """Keep the real allowlist/DNS session boundary; fake only aiohttp I/O."""
    downloads = _DownloadSession(responses)
    clients = []
    connectors = []

    class TCPConnector:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.closed = False
            connectors.append(self)

        async def close(self):
            self.closed = True

    class ClientSession:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.connector = kwargs["connector"]
            self.entered = False
            self.exited = False
            self.closed = False
            clients.append(self)

        async def __aenter__(self):
            self.entered = True
            return self

        async def __aexit__(self, *_args):
            self.exited = True
            await self.close()
            return False

        async def close(self):
            self.closed = True
            await self.connector.close()

        def get(self, url, **kwargs):
            return downloads.get(url, **kwargs)

    monkeypatch.setattr(modul.aiohttp, "TCPConnector", TCPConnector)
    monkeypatch.setattr(modul.aiohttp, "ClientSession", ClientSession)
    return downloads, clients, connectors


def _global_submission_dns(monkeypatch):
    lookup = AsyncMock(
        return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    return lookup


@pytest.mark.asyncio
async def test_redgifs_dns_lookup_ma_kratky_timeout(monkeypatch):
    service = Daily18Service()
    lookup_started = asyncio.Event()

    async def stuck_lookup(*_args, **_kwargs):
        lookup_started.set()
        await asyncio.Event().wait()

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", stuck_lookup)
    monkeypatch.setattr(modul, "REDGIFS_DNS_TIMEOUT_S", 0.01, raising=False)

    assert await service._resolve_redgifs_target("https://media.redgifs.com/A.mp4") is None
    assert lookup_started.is_set()


@pytest.mark.asyncio
async def test_redgifs_session_pouziva_overenou_ip_bez_druheho_dns(monkeypatch):
    service = Daily18Service()
    loop = asyncio.get_running_loop()
    lookup = AsyncMock(
        return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
    )
    monkeypatch.setattr(loop, "getaddrinfo", lookup)
    timeout = aiohttp.ClientTimeout(connect=5, total=20)

    async with service._redgifs_session("https://media.redgifs.com/A.mp4", timeout) as session:
        assert session is not None
        pinned = await session.connector._resolver.resolve("media.redgifs.com", 443)

    assert lookup.await_count == 1
    assert [record["host"] for record in pinned] == ["93.184.216.34"]


@pytest.mark.asyncio
async def test_stahni_redgifs_odmitne_stream_po_prekroceni_limitu():
    response = _FakeOdpoved(b"abcdefgh", headers={"Content-Type": "video/mp4"})
    service = _download_service(_DownloadSession([response]))

    assert await service.stahni_redgifs("https://media.redgifs.com/A.mp4", max_bytes=5) is None


@pytest.mark.asyncio
async def test_stahni_redgifs_streamuje_s_vypnutymi_redirecty_a_timeoutem():
    response = _FakeOdpoved(b"video-data")
    session = _DownloadSession([response])
    service = _download_service(session)

    result = await service.stahni_redgifs("https://media.redgifs.com/A.mp4", max_bytes=100)

    assert result == b"video-data"
    _, kwargs = session.calls[0]
    assert kwargs["allow_redirects"] is False
    assert service.download_timeouts[0].connect == 5
    assert service.download_timeouts[0].total == 20


@pytest.mark.asyncio
async def test_stahni_redgifs_odmitne_spatny_mime():
    response = _FakeOdpoved(
        b"not-video",
        headers={"Content-Length": "9", "Content-Type": "text/html"},
    )
    service = _download_service(_DownloadSession([response]))

    assert await service.stahni_redgifs("https://media.redgifs.com/A.mp4", max_bytes=100) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        "https://redgifs.com.evil.example/A.mp4",
        "https://127.0.0.1/A.mp4",
    ],
)
async def test_stahni_redgifs_nepokracuje_na_nebezpecny_redirect(location):
    response = _FakeOdpoved(
        b"",
        status=302,
        headers={"Location": location, "Content-Type": "text/html"},
    )
    session = _DownloadSession([response])
    original = "https://media.redgifs.com/A.mp4"
    service = _download_service(session, allowed_urls={original})

    assert await service.stahni_redgifs(original, max_bytes=100) is None
    assert len(session.calls) == 1
    assert service.download_urls == [original, location]


@pytest.mark.asyncio
async def test_stahni_redgifs_timeout_skonci_bez_prilohy():
    service = _download_service(_DownloadSession([TimeoutError()]))

    assert await service.stahni_redgifs("https://media.redgifs.com/A.mp4", max_bytes=100) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["video/webm", "application/octet-stream"])
async def test_stahni_redgifs_vyzaduje_presne_mp4_mime(content_type):
    response = _FakeOdpoved(b"not-mp4", headers={"Content-Type": content_type})
    service = _download_service(_DownloadSession([response]))

    assert await service.stahni_redgifs("https://media.redgifs.com/A.mp4", max_bytes=100) is None


@pytest.mark.asyncio
async def test_stahni_redgifs_normalizuje_validni_mp4_mime_s_parametrem():
    response = _FakeOdpoved(b"mp4-data", headers={"Content-Type": "Video/MP4; charset=binary"})
    service = _download_service(_DownloadSession([response]))

    assert (
        await service.stahni_redgifs("https://media.redgifs.com/A.mp4", max_bytes=100)
        == b"mp4-data"
    )


@pytest.mark.asyncio
async def test_stahni_submission_media_streamuje_pouze_image_bez_redirectu_a_s_limitem():
    response = _FakeOdpoved(b"image-data", headers={"Content-Type": "image/jpeg"})
    session = _DownloadSession([response])
    service = _submission_download_service(session)

    result = await service.stahni_submission_media(
        "https://cdn.donmai.us/original/x.jpg", source_kind="danbooru", max_bytes=100
    )

    assert result == b"image-data"
    _url, kwargs = session.calls[0]
    assert kwargs["allow_redirects"] is False
    assert service.download_timeouts[0].connect == 5
    assert service.download_timeouts[0].total == 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        _FakeOdpoved(b"not-image", headers={"Content-Type": "text/html"}),
        _FakeOdpoved(b"abcdefgh", headers={"Content-Type": "image/jpeg"}),
    ],
)
async def test_stahni_submission_media_fail_closed_pro_spatny_mime_nebo_stream_limit(response):
    service = _submission_download_service(_DownloadSession([response]))

    assert (
        await service.stahni_submission_media(
            "https://cdn.donmai.us/original/x.jpg", source_kind="danbooru", max_bytes=5
        )
        is None
    )


@pytest.mark.asyncio
async def test_stahni_submission_media_private_redirect_hits_real_url_dns_boundary(monkeypatch):
    original = "https://cdn.donmai.us/original/x.jpg"
    private_redirect = "https://127.0.0.1/secret.jpg"
    response = _FakeOdpoved(
        b"", status=302, headers={"Location": private_redirect, "Content-Type": "text/html"}
    )
    downloads, clients, _connectors = _actual_submission_http(monkeypatch, [response])
    lookup = _global_submission_dns(monkeypatch)

    assert (
        await Daily18Service().stahni_submission_media(
            original, source_kind="danbooru", max_bytes=100
        )
        is None
    )
    assert [call[0] for call in downloads.calls] == [original]
    assert lookup.await_count == 1
    assert len(clients) == 1


@pytest.mark.asyncio
async def test_stahni_submission_media_timeout_hits_real_session_boundary(monkeypatch):
    original = "https://cdn.donmai.us/original/x.jpg"
    downloads, clients, connectors = _actual_submission_http(monkeypatch, [TimeoutError()])
    lookup = _global_submission_dns(monkeypatch)

    result = await Daily18Service().stahni_submission_media(
        original, source_kind="danbooru", max_bytes=100
    )

    assert result is None
    assert [call[0] for call in downloads.calls] == [original]
    assert lookup.await_count == 1
    assert clients[0].entered is True
    assert clients[0].exited is True
    assert clients[0].closed is True
    assert connectors[0].closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://user:pass@cdn.donmai.us/original/x.jpg",
        "https://cdn.donmai.us:444/original/x.jpg",
        "https://127.0.0.1/original/x.jpg",
    ],
)
async def test_submission_media_url_rejects_credentials_port_and_ip(url):
    assert not Daily18Service._submission_media_url_allowed(url, "danbooru")


@pytest.mark.asyncio
async def test_redgifs_url_s_privatenim_dns_cilem_je_odmitnuta(monkeypatch):
    service = Daily18Service()
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        AsyncMock(
            return_value=[
                (2, 1, 6, "", ("10.0.0.8", 443)),
            ]
        ),
    )

    assert not await service._redgifs_url_is_safe("https://media.redgifs.com/A.mp4")


@pytest.mark.asyncio
async def test_video_na_gif_odmitne_vystup_na_limitu(monkeypatch):
    service = Daily18Service()
    converted = []

    def fake_convert(_mp4, _seconds, _width, _fps, max_output_bytes):
        converted.append(max_output_bytes)
        return b"x" * max_output_bytes

    monkeypatch.setattr(service, "_preved", fake_convert)

    assert await service.video_na_gif(b"mp4", max_output_bytes=16) is None
    assert converted == [16, 16, 16]


def test_preved_ffmpeg_ma_hard_limit_timeout_a_uklidi_presny_limit(tmp_path, monkeypatch):
    """A byte-exact FFmpeg result must be rejected and its temporary GIF removed."""
    import subprocess

    import imageio_ffmpeg

    service = Daily18Service()
    mp4 = tmp_path / "input.mp4"
    mp4.write_bytes(b"mp4")
    gif = mp4.with_suffix(".400.gif")
    observed = {}

    def fake_run(command, **kwargs):
        observed["command"] = command
        observed["kwargs"] = kwargs
        gif.write_bytes(b"x" * 12)

    monkeypatch.setattr(imageio_ffmpeg, "get_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert service._preved(mp4, 6, 400, 12, 12) is None
    assert observed["command"][observed["command"].index("-fs") + 1] == "12"
    assert observed["kwargs"]["timeout"] == 45
    assert not gif.exists()


@pytest.mark.asyncio
async def test_video_na_gif_propaguje_cancelled_error_bez_vysledku(monkeypatch):
    """Cancelling the caller must not turn a partially converted file into a postable result."""
    import threading

    service = Daily18Service()
    started = threading.Event()
    release = threading.Event()

    def blocked_convert(*_args):
        started.set()
        release.wait(timeout=1)
        return b"gif"

    monkeypatch.setattr(service, "_preved", blocked_convert)
    task = asyncio.create_task(service.video_na_gif(b"mp4", max_output_bytes=16))
    await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()


class _ExactItemSession:
    def __init__(self, payload, *, status=200):
        self.payload = payload
        self.status = status
        self.calls = []

    def get(self, url, *, params=None, headers=None):
        self.calls.append((url, params, headers))
        if url.endswith("/auth/temporary"):
            return _FakeRedgifsResponse({"token": "temporary-token"})
        return _FakeRedgifsResponse(self.payload, self.status)


@pytest.mark.asyncio
async def test_exact_redgifs_nacte_id_a_pusti_jen_live_hard_gates():
    service = Daily18Service()
    session = _ExactItemSession({"gif": _gif("Solo", "Female")})

    async def _sess():
        return session

    service._sess = _sess
    service.stahni_redgifs = AsyncMock(return_value=b"mp4")
    service.video_na_gif = AsyncMock(return_value=b"gif")
    source = SubmissionSource("holka", "redgifs", "Abc123", "https://www.redgifs.com/watch/Abc123")

    outcome = await service.over_navrh(
        source,
        global_seen=set(),
        max_output_bytes=8 * 1024 * 1024,
    )

    assert outcome.reason is None
    assert outcome.validated is not None
    assert outcome.validated.media_key == "redgifs:Abc123"
    assert outcome.validated.redgifs is not None
    assert session.calls[-1][0] == "https://api.redgifs.com/v2/gifs/Abc123"
    service.stahni_redgifs.assert_awaited_once_with(
        "https://media.redgifs.com/Abc123.mp4", max_bytes=64 * 1024 * 1024
    )
    service.video_na_gif.assert_awaited_once_with(b"mp4", max_output_bytes=8 * 1024 * 1024)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "seen", "reason"),
    [
        ({"published": False}, set(), "unpublished"),
        ({"verified": False}, set(), "unverified"),
        ({"tags": ["Solo", "Female", "Teen"]}, set(), "unsafe_age"),
        ({}, {"redgifs:Abc123"}, "already_seen"),
    ],
)
async def test_exact_redgifs_removed_unsafe_nebo_videny_fail_closed(overrides, seen, reason):
    service = Daily18Service()
    session = _ExactItemSession({"gif": _gif("Solo", "Female", **overrides)})

    async def _sess():
        return session

    service._sess = _sess
    service.stahni_redgifs = AsyncMock(return_value=b"mp4")
    service.video_na_gif = AsyncMock(return_value=b"gif")
    source = SubmissionSource("holka", "redgifs", "Abc123", "https://www.redgifs.com/watch/Abc123")

    outcome = await service.over_navrh(
        source,
        global_seen=seen,
        max_output_bytes=8 * 1024 * 1024,
    )

    assert outcome.validated is None
    assert outcome.reason == reason
    service.stahni_redgifs.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_redgifs_validni_metadata_s_nebezpecnym_nebo_velkym_telem_neprojde():
    source = SubmissionSource("holka", "redgifs", "Abc123", "https://www.redgifs.com/watch/Abc123")
    service = Daily18Service()
    session = _ExactItemSession({"gif": _gif("Solo", "Female")})

    async def _sess():
        return session

    service._sess = _sess
    service.stahni_redgifs = AsyncMock(return_value=None)
    outcome = await service.over_navrh(
        source,
        global_seen=set(),
        max_output_bytes=8 * 1024 * 1024,
    )
    assert outcome.validated is None
    assert outcome.reason == "media_unavailable"


@pytest.mark.asyncio
async def test_exact_anime_pouzije_povoleny_provider_a_stavajici_filtr():
    service = Daily18Service()
    payload = {
        "id": 123,
        "tag_string": "cat_girl solo",
        "rating": "e",
        "file_url": "https://cdn.donmai.us/original/a/b/test.jpg",
        "is_banned": False,
        "is_deleted": False,
    }
    session = _ExactItemSession(payload)

    async def _sess():
        return session

    service._sess = _sess
    service.stahni_submission_media = AsyncMock(return_value=b"image")
    source = SubmissionSource("anime", "danbooru", "123", "https://danbooru.donmai.us/posts/123")

    outcome = await service.over_navrh(
        source,
        global_seen=set(),
        max_output_bytes=8 * 1024 * 1024,
    )

    assert outcome.reason is None
    assert outcome.validated is not None
    assert outcome.validated.anime["klic"] == "danbooru:123"
    assert session.calls[-1][0] == "https://danbooru.donmai.us/posts/123.json"
    service.stahni_submission_media.assert_awaited_once_with(
        payload["file_url"],
        source_kind="danbooru",
        max_bytes=8 * 1024 * 1024,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rating", [None, "", "safe", 1])
async def test_exact_anime_bez_normalizovaneho_explicitniho_ratingu_fail_closed(rating):
    service = Daily18Service()
    payload = {
        "id": 123,
        "tag_string": "catgirl solo",
        "rating": rating,
        "file_url": "https://cdn.donmai.us/original/a/b/test.jpg",
        "is_banned": False,
        "is_deleted": False,
    }
    session = _ExactItemSession(payload)

    async def _sess():
        return session

    service._sess = _sess
    service.stahni_submission_media = AsyncMock(return_value=b"image")
    outcome = await service.over_navrh(
        SubmissionSource("anime", "danbooru", "123", "https://danbooru.donmai.us/posts/123"),
        global_seen=set(),
        max_output_bytes=8 * 1024 * 1024,
    )

    assert outcome.validated is None
    assert outcome.reason == "unsafe_anime"
    service.stahni_submission_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_anime_smazany_nebo_jine_id_fail_closed():
    source = SubmissionSource("anime", "konachan", "123", "https://konachan.com/post/show/123")
    for payload in (
        [],
        [{"id": 999, "tags": "solo", "rating": "e", "file_url": "https://konachan.com/x.jpg"}],
        [{"id": 123, "tags": "guro", "rating": "e", "file_url": "https://konachan.com/x.jpg"}],
    ):
        service = Daily18Service()
        session = _ExactItemSession(payload)

        async def _sess(current=session):
            return current

        service._sess = _sess
        service.stahni_submission_media = AsyncMock(return_value=b"image")
        outcome = await service.over_navrh(
            source,
            global_seen=set(),
            max_output_bytes=8 * 1024 * 1024,
        )
        assert outcome.validated is None
        service.stahni_submission_media.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_anime_bez_kockoholciho_tagu_neprojde():
    service = Daily18Service()
    payload = {
        "id": 123,
        "tag_string": "catgirl solo 1girl",
        "rating": "e",
        "file_url": "https://cdn.donmai.us/original/a/b/test.jpg",
        "is_banned": False,
        "is_deleted": False,
    }
    session = _ExactItemSession(payload)

    async def _sess():
        return session

    service._sess = _sess
    service.stahni_submission_media = AsyncMock(return_value=b"image")
    outcome = await service.over_navrh(
        SubmissionSource("anime", "danbooru", "123", "https://danbooru.donmai.us/posts/123"),
        global_seen=set(),
        max_output_bytes=8 * 1024 * 1024,
    )

    assert outcome.validated is None
    assert outcome.reason == "unsafe_anime"
    service.stahni_submission_media.assert_not_awaited()


# --------------------------------------------------------------------------- #
# Catgirl of the day (booru)
# --------------------------------------------------------------------------- #


def test_booru_dotazy_vyzaduji_kockoholky_a_explicit():
    urls = {zdroj.jmeno: zdroj.url for zdroj in modul.ZDROJE}

    # Danbooru allows only two tags for anonymous (logged-out) users.
    assert "tags=rating%3Aexplicit+cat_girl&" in urls["danbooru"]
    assert "tags=rating%3Aexplicit+nekomimi&" in urls["konachan"]
    assert "tags=rating%3Aexplicit+nekomimi&" in urls["yandere"]


def _booru(ident, tags, rating="e", url=None):
    return {
        "id": ident,
        "tag_string": tags,
        "rating": rating,
        "file_url": url or f"https://cdn.donmai.us/original/{ident}.jpg",
        "is_banned": False,
        "is_deleted": False,
    }


def _anime_service(monkeypatch, items):
    service = Daily18Service()
    pages = {"danbooru": items}

    async def _stranka(zdroj):
        return [dict(item) for item in pages.get(zdroj.jmeno, [])]

    async def _nespi(_delay):
        return None

    service._stahni_stranku = _stranka
    monkeypatch.setattr(modul.asyncio, "sleep", _nespi)
    return service


@pytest.mark.asyncio
async def test_anime_zahodi_bez_ratingu_bez_kockoholky_a_zakazane(monkeypatch):
    service = _anime_service(
        monkeypatch,
        [
            _booru(1, "cat_girl solo", rating=None),
            _booru(2, "1girl solo nude"),
            _booru(3, "cat_ears loli"),
            _booru(4, "cat_ears young"),
            _booru(5, "cat_tail kindergarten"),
            _booru(6, "nekomimi elementary_school_student"),
            _booru(7, "animal_ear_fluff solo", rating="s"),
            _booru(8, "cat_ears solo", rating="q"),
        ],
    )

    vysledek = await service.anime_obrazek(set(), rng=Random(1))

    assert vysledek is not None and vysledek["id"] == 8
    assert vysledek["klic"] == "danbooru:8"


@pytest.mark.asyncio
async def test_anime_bez_pouzitelneho_kandidata_vrati_none(monkeypatch):
    service = _anime_service(monkeypatch, [_booru(1, "1girl solo"), _booru(2, "cat_girl")])

    assert await service.anime_obrazek({"danbooru:2"}, rng=Random(1)) is None


@pytest.mark.asyncio
async def test_anime_learning_upredni_oblibene_tagy_jen_mezi_bezpecnymi(monkeypatch):
    from bot.utils.daily18_rating import LearningProfile

    profile = LearningProfile.from_aggregates(
        "anime",
        configured_queries=(),
        query_rows=(),
        tag_rows=(
            {"tag": "maid", "likes": 1000, "dislikes": 0, "voters": 3},
            {"tag": "thighhighs", "likes": 1000, "dislikes": 0, "voters": 3},
            {"tag": "nude", "likes": 0, "dislikes": 1000, "voters": 3},
        ),
        eligible_vote_count=3000,
    )
    items = [_booru(ident, "cat_girl solo nude") for ident in range(1, 10)]
    items.append(_booru(50, "cat_girl maid thighhighs"))
    items.append(_booru(51, "cat_girl maid thighhighs loli"))

    for seed in range(20):
        service = _anime_service(monkeypatch, items)
        vysledek = await service.anime_obrazek(set(), profile=profile, rng=Random(seed))
        assert vysledek is not None and vysledek["id"] == 50


@pytest.mark.asyncio
async def test_anime_zmrazeny_nebo_chybejici_profil_vybira_neutralne(monkeypatch):
    from bot.utils.daily18_rating import LearningProfile

    items = [_booru(ident, "cat_girl solo nude") for ident in range(1, 10)]
    items.append(_booru(50, "cat_girl maid thighhighs"))
    frozen = LearningProfile.neutral("anime", frozen=True)

    vybrane = set()
    for seed in range(30):
        for profile in (None, frozen):
            service = _anime_service(monkeypatch, items)
            vysledek = await service.anime_obrazek(set(), profile=profile, rng=Random(seed))
            assert vysledek is not None
            vybrane.add(vysledek["id"])
    assert len(vybrane) > 2


def test_vyber_anime_kandidata_respektuje_okno_jedne_jednotky():
    from bot.utils.daily18_rating import LearningProfile

    profile = LearningProfile(
        "anime",
        tag_affinities=(("cat_ears", 0.75), ("maid", 0.5), ("nude", -0.75)),
    )
    best = {"id": 1, "tagy": "cat_ears maid"}
    close = {"id": 2, "tagy": "cat_ears"}
    far = {"id": 3, "tagy": "nude"}

    vybrane = {
        modul.vyber_anime_kandidata([best, close, far], profile, Random(seed))["id"]
        for seed in range(40)
    }

    assert vybrane == {1, 2}
    assert modul.anime_skore(best, profile) == pytest.approx(1.25)
    assert modul.anime_skore(best, None) == 0.0
    with pytest.raises(ValueError):
        modul.vyber_anime_kandidata([], profile, Random(1))
