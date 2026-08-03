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


@pytest.mark.asyncio
async def test_stahne_se_cele_video_ne_jen_prvni_kus():
    """
    Regrese na konkrétní chybu. Data chodí po 1 kB kusech; kdyby se čtlo přes
    `content.read()`, vrátil by se jen první kus a nikdo by si toho nevšiml,
    protože useknuté mp4 má pořád platnou hlavičku.
    """
    data = bytes(range(256)) * 4000  # ~1 MB, po 1 kB kusech
    got = await _sluzba(data).stahni_video(_p(), 25.0)
    assert got is not None
    assert len(got) == len(data)
    assert got == data


@pytest.mark.asyncio
async def test_prilis_velke_video_se_nestahuje():
    """Velikost se ověřuje předem přes HEAD — stahovat 50 MB nazmar nemá smysl."""
    velke = b"x" * (3 * 1024 * 1024)
    assert await _sluzba(velke).stahni_video(_p(), 1.0) is None


@pytest.mark.asyncio
async def test_chyba_serveru_vrati_none():
    """``None`` znamená „pošli aspoň odkaz", ne pád."""
    assert await _sluzba(b"data", status=500).stahni_video(_p(), 25.0) is None


@pytest.mark.asyncio
async def test_bez_url_se_nic_nedeje():
    assert await _sluzba(b"data").stahni_video({}, 25.0) is None


# --------------------------------------------------------------------------- #
# Vtip dne
# --------------------------------------------------------------------------- #


class _FakeAI:
    def __init__(self, odpoved="Přijde chlap do baru…"):
        self._odpoved = odpoved
        self.volano = 0

    async def quick_prompt(self, *_a, **_kw):
        self.volano += 1
        return self._odpoved


@pytest.mark.asyncio
async def test_vtip_si_najde_ai_az_pri_pouziti(monkeypatch):
    """
    Regrese na chybu z prvního ostrého běhu.

    Cogy se načítají dřív, než doběhne inicializace AI, takže služba vytvořená
    v konstruktoru dostala `None` a vtip tiše selhal. Navenek to vypadalo jako
    výpadek Groqu, ne jako chyba zapojení — a to je ten druh chyby, který se
    hledá nejhůř.
    """
    import bot.utils.ai_helper as helper

    fake = _FakeAI()
    monkeypatch.setattr(helper, "get_ai_service", lambda: fake)

    # Služba postavená BEZ AI, jak se to děje při startu bota.
    s = Daily18Service(ai_service=None)
    try:
        text = await s.vtip()
    finally:
        await s.close()

    assert text == "Přijde chlap do baru…"
    assert fake.volano == 1


@pytest.mark.asyncio
async def test_vtip_bez_ai_vrati_none(monkeypatch):
    """Když AI opravdu není, vrací se None — ne pád a ne zástupný text."""
    import bot.utils.ai_helper as helper

    monkeypatch.setattr(helper, "get_ai_service", lambda: None)
    s = Daily18Service(ai_service=None)
    try:
        assert await s.vtip() is None
    finally:
        await s.close()
