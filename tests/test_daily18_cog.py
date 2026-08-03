# tests/test_daily18_cog.py
#
# Pojistky kolem denních 18+ příspěvků.
#
# Filtr obsahu má vlastní soubor (test_daily18_logic.py). Tady jde o to, co ho
# obklopuje: kam se smí posílat, co se stane při výpadku zdroje a jestli ruční
# test nespotřebuje dnešní automatický příspěvek.
from __future__ import annotations

from types import SimpleNamespace

import pytest

from bot.cogs.daily18_cog import Daily18Cog, Krmivo

KANAL = 878010659424583711


class _FakeKanal:
    """Textový kanál s přepínatelným příznakem 18+."""

    def __init__(self, nsfw: bool):
        self.id = KANAL
        self.name = "kockoholky"
        self._nsfw = nsfw
        self.poslano: list[dict] = []

    def is_nsfw(self) -> bool:
        return self._nsfw

    async def send(self, **kwargs):
        self.poslano.append(kwargs)
        return SimpleNamespace(id=1)


def _cog(kanal):
    cog = Daily18Cog.__new__(Daily18Cog)
    cog.bot = SimpleNamespace(get_channel=lambda _id: kanal)
    cog.embed_logger = None
    cog.service = None
    return cog


@pytest.fixture(autouse=True)
def _bez_discordu(monkeypatch):
    """
    `_overeny_kanal` trvá na `discord.TextChannel`. Fake kanál jím není, takže
    se ta kontrola pro účely testu zaměří jen na to, co se testuje — příznak
    18+ a dostupnost.
    """
    import bot.cogs.daily18_cog as modul

    monkeypatch.setattr(modul.discord, "TextChannel", _FakeKanal)


@pytest.mark.asyncio
async def test_do_kanalu_bez_18_se_neposila():
    """
    Nejdůležitější pojistka po filtru tagů.

    Příznak 18+ jde na Discordu kdykoli vypnout a nikdo si toho nevšimne. Kdyby
    se kontroloval jen při startu, bot by po takové změně posílal dál do kanálu,
    který už mezi věkově omezené nepatří — a to je porušení Discord ToS u bota,
    který už jednou v karanténě byl.
    """
    kanal = _FakeKanal(nsfw=False)
    assert await _cog(kanal)._overeny_kanal(KANAL) is None
    assert kanal.poslano == []


@pytest.mark.asyncio
async def test_do_kanalu_s_18_se_posilat_smi():
    """Druhá strana — pojistka nesmí zablokovat i to, co je v pořádku."""
    kanal = _FakeKanal(nsfw=True)
    assert await _cog(kanal)._overeny_kanal(KANAL) is kanal


@pytest.mark.asyncio
async def test_nedostupny_kanal_neshodi_bota():
    cog = Daily18Cog.__new__(Daily18Cog)

    async def _chybi(_id):
        raise RuntimeError("kanál neexistuje")

    cog.bot = SimpleNamespace(get_channel=lambda _id: None, fetch_channel=_chybi)
    with pytest.raises(RuntimeError):
        # RuntimeError projde — chytá se jen discord.HTTPException. Test to
        # drží explicitně, aby změna chování byla vidět jako změna testu.
        await cog._overeny_kanal(KANAL)


@pytest.mark.asyncio
async def test_bez_kategorii_se_nic_neposila():
    """
    Krmivo se skutečnými lidmi se bez zadaných kategorií nesmí rozjet. Prázdný
    seznam by jinak znamenal „ber cokoli z trendů", což je přesně to, čemu se
    u obsahu se skutečnými lidmi vyhýbáme.
    """
    import bot.cogs.daily18_cog as modul

    kanal = _FakeKanal(nsfw=True)
    cog = _cog(kanal)
    puvodni = modul.TAGY_PODLE_KRMIVA["holka"]
    modul.TAGY_PODLE_KRMIVA["holka"] = []
    try:
        vysledek = await cog.posli(Krmivo("holka", KANAL, "redgifs", "Holka dne"))
    finally:
        modul.TAGY_PODLE_KRMIVA["holka"] = puvodni

    assert "kategorie" in vysledek
    assert kanal.poslano == []


def test_overeni_tvurci_jsou_vychozi():
    """
    Jediná kontrola, která u skutečných lidí něco znamená, nesmí být vypnutá
    omylem. Kdyby výchozí hodnota byla False, nikdo by si toho nevšiml.
    """
    import bot.cogs.daily18_cog as modul

    assert modul.JEN_OVERENI is True


@pytest.mark.asyncio
async def test_selhani_zdroje_neposle_nic(monkeypatch):
    """Když zdroj nic nevrátí, den se prostě přeskočí — nic zástupného."""
    import bot.cogs.daily18_cog as modul

    kanal = _FakeKanal(nsfw=True)
    cog = _cog(kanal)

    async def _nic(*_a, **_kw):
        return None, None

    monkeypatch.setattr(cog, "_priprav", _nic)
    monkeypatch.setattr(modul.Daily18Queries, "videne", staticmethod(lambda *_a, **_k: _prazdno()))

    vysledek = await cog.posli(Krmivo("anime", KANAL, "anime", "Anime"))
    assert "nic použitelného" in vysledek
    assert kanal.poslano == []


async def _prazdno():
    return set()


# --------------------------------------------------------------------------- #
# Podoba příspěvku
#
# Vzhled se testuje proto, že se na něj přišlo stěžovat: první verze posílala
# holý odkaz na .mp4, protože video do embedu nejde. Řešení je embed + video
# jako příloha. Tyhle testy hlídají, že se to nezvrhne zpátky.
# --------------------------------------------------------------------------- #


class _SluzbaSVideem:
    def __init__(self, data: bytes | None):
        self._data = data

    async def redgifs_video(self, **_kw):
        return {
            "id": "abc123",
            "video": "https://media.redgifs.com/Abc.mp4",
            "video_sd": "https://media.redgifs.com/Abc-mobile.mp4",
            "nahled": "https://media.redgifs.com/Abc-poster.jpg",
            "autor": "nekdo",
            "tag": "Boobs",
            "tagy": ["Amateur", "Cute"],
            "odkaz": "https://www.redgifs.com/watch/abc123",
            "klic": "redgifs:abc123",
        }

    async def stahni_video(self, _p, _limit):
        return self._data


@pytest.mark.asyncio
async def test_video_jde_jako_priloha_s_embedem():
    """
    Kvůli tomuhle to vzniklo: holý odkaz vypadá jako holý odkaz. Embed dává
    popis a příloha se v kanálu vykreslí jako přehrávač.
    """
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem(b"\x00" * 100)

    payload, klic = await cog._priprav(Krmivo("holka", KANAL, "redgifs", "Holka dne"), set())

    assert "embed" in payload
    assert "file" in payload
    assert payload["file"].filename == "abc123.mp4"
    assert klic == "redgifs:abc123"
    # Žádný holý odkaz v textu — od toho je embed.
    assert "content" not in payload


@pytest.mark.asyncio
async def test_kdyz_se_video_nestahne_zbyde_hezky_embed():
    """
    Velké video nebo výpadek nesmí znamenat ošklivou zprávu. Náhradou je embed
    s náhledovým obrázkem a odkazem — pořád to vypadá jako u anime, jen se to
    nepřehraje na místě.
    """
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem(None)

    payload, _ = await cog._priprav(Krmivo("holka", KANAL, "redgifs", "Holka dne"), set())

    assert "file" not in payload
    emb = payload["embed"]
    assert emb.image.url == "https://media.redgifs.com/Abc-poster.jpg"
    assert "Přehrát" in (emb.description or "")


@pytest.mark.asyncio
async def test_embed_uvadi_tvurce_i_kategorii():
    """Kdo a z čeho — bez toho je z příspěvku anonymní obrázek."""
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem(b"x")

    payload, _ = await cog._priprav(Krmivo("holka", KANAL, "redgifs", "Holka dne"), set())
    pole = {f.name: f.value for f in payload["embed"].fields}

    assert pole["Kategorie"] == "Boobs"
    assert "nekdo" in pole["Tvůrce"]
    assert "ověřený" in payload["embed"].footer.text


def test_kazde_krmivo_ma_sve_kategorie():
    """
    Pojistka proti tichému selhání. Krmivo bez kategorií se nikdy nepošle a
    v logu o tom nic nebude — jen ta místnost prostě zůstane prázdná a nikdo
    to týdny nespojí s tím, že někdo přejmenoval klíč.
    """
    import bot.cogs.daily18_cog as modul

    for krmivo in modul._krmiva():
        if krmivo.druh != "redgifs":
            continue
        assert modul.TAGY_PODLE_KRMIVA.get(krmivo.klic), f"krmivo {krmivo.klic!r} nemá kategorie"


def test_srandicky_miri_na_humorne_kategorie():
    """
    RedGifs má `Funny Porn` jako skutečnou kategorii a mezi tagy jejích
    výsledků se opakuje `r/NSFWFunny`. Kdyby se odsud vytratila, kanál by
    dostával obyčejné porno a nikdo by nepoznal, že se změnilo zadání.
    """
    import bot.cogs.daily18_cog as modul

    assert "Funny Porn" in modul.TAGY_PODLE_KRMIVA["sranda"]
