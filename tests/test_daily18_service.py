# tests/test_daily18_service.py
#
# Stahování videa pro denní příspěvek.
#
# Vzniklo kvůli chybě, která se tvářila jako úspěch: `aiohttp` metoda
# `content.read(n)` vrací **až** n bajtů, ne přesně n — vrátí, co má zrovna
# v bufferu. Z devatenáctimegového videa tak přišlo 20 kB, funkce hlásila
# hotovo a Discord dostal useknutý soubor. Nic nespadlo, jen by se to
# nepřehrálo.
from __future__ import annotations

from random import Random

import pytest

from bot.services.daily18_service import Daily18Service
from bot.utils.daily18_redgifs import REDGIFS_POLICIES


class _FakeContent:
    """Tělo odpovědi, které chodí po malých kusech — jako skutečná síť."""

    def __init__(self, data: bytes, kus: int = 1024):
        self._data = data
        self._kus = kus

    async def iter_chunked(self, _n):
        for i in range(0, len(self._data), self._kus):
            yield self._data[i : i + self._kus]

    async def read(self, n=-1):
        """Schválně vrací jen první kus — přesně tak, jak to dělá aiohttp."""
        return self._data[: self._kus]


class _FakeOdpoved:
    def __init__(self, data: bytes, status: int = 200):
        self.status = status
        self.content = _FakeContent(data)
        self.headers = {"Content-Length": str(len(data))}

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

    def get(self, _url):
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
    assert {call["tags"] for call in calls} <= {
        "Solo Female",
        "Natural Tits",
        "MILF",
        "Boobs",
    }
    assert all(call["type"] == "g" for call in calls)
    assert diag.rejected["unsafe_age"] == 1


@pytest.mark.asyncio
async def test_redgifs_429_skonci_bez_nepresneho_fallbacku():
    service = _service_with_status(429)

    media, diag = await service.redgifs_video(
        policy=REDGIFS_POLICIES["sranda"], global_seen=set(), rng=Random(1)
    )

    assert media is None
    assert diag.rejected["http_429"] >= 1


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], "temporary-token"])
async def test_redgifs_neplatny_json_temporary_tokenu_skonci_bez_site(payload):
    service, session = _service_with_malformed_token(payload)

    media, diagnostics = await service.redgifs_video(
        policy=REDGIFS_POLICIES["sranda"], global_seen=set(), rng=Random(1)
    )

    assert media is None
    assert diagnostics.rejected == {"token_failure": 1}
    assert session.calls == ["https://api.redgifs.com/v2/auth/temporary"]


# --------------------------------------------------------------------------- #
# Kontrola překladu
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text",
    [
        "Lidské oko nikdy neroste, ale nos a uši rostou pořád.",
        "První píseň přehraná v rádiu.",
        "Guinnessova kniha rekordů je nejčastěji kradená kniha.",
    ],
)
def test_cesky_preklad_se_pozna(text):
    from bot.services.daily18_service import _vypada_cesky

    assert _vypada_cesky(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "The human eye never grows, but nose and ears never stop growing.",
        "In 1778, fashionable women of Paris never went out in blustery weather.",
    ],
)
def test_nepreloezeny_originial_se_pozna(text):
    """
    Model občas vrátí anglický originál a tvrdí, že přeložil — a pak má jeden
    kanál češtinu a druhý ne (což se 2026-08-03 v produkci stalo). Diakritika
    je nejlevnější způsob, jak to poznat.
    """
    from bot.services.daily18_service import _vypada_cesky

    assert _vypada_cesky(text) is False
