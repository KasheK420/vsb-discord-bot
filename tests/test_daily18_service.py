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

import pytest

from bot.services.daily18_service import Daily18Service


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
