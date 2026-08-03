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
# Testuje se, protože se na to přišlo stěžovat dvakrát. Nejdřív se posílal holý
# odkaz na .mp4, pak video jako příloha — a to Discord vykreslí VEDLE zprávy,
# ne uvnitř embedu. Funguje až odkaz na stránku videa, ze kterého si Discord
# přes OpenGraph poskládá vlastní embed s přehrávačem.
# --------------------------------------------------------------------------- #


class _SluzbaSVideem:
    async def redgifs_video(self, **_kw):
        return {
            "id": "abc123",
            "video": "https://media.redgifs.com/Abc.mp4",
            "nahled": "https://media.redgifs.com/Abc-poster.jpg",
            "autor": "nekdo",
            "tag": "Boobs",
            "tagy": ["Amateur", "Cute"],
            "odkaz": "https://www.redgifs.com/watch/abc123",
            "klic": "redgifs:abc123",
        }

    async def fakt(self):
        return "Lidské oko nikdy neroste."


async def _priprav_a_ozdob(cog, krmivo):
    payload, klic = await cog._priprav(krmivo, set())
    await cog._ozdob(payload, krmivo, None)
    return payload, klic


@pytest.mark.asyncio
async def test_posila_se_odkaz_na_stranku_ne_na_soubor():
    """
    Jádro problému. `media.redgifs.com/X.mp4` je soubor — Discord ho pověsí
    vedle zprávy jako přílohu. `redgifs.com/watch/X` je stránka s OpenGraph
    tagy, ze které Discord udělá embed s přehrávačem uvnitř.
    """
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem()

    payload, klic = await _priprav_a_ozdob(cog, Krmivo("holka", KANAL, "redgifs", "Holka dne"))

    assert "https://www.redgifs.com/watch/abc123" in payload["content"]
    assert ".mp4" not in payload["content"]
    assert "file" not in payload
    assert klic == "redgifs:abc123"


@pytest.mark.asyncio
async def test_zadny_vlastni_embed_u_videa():
    """
    Vlastní embed vedle rozbaleného odkazu by znamenal dva embedy pod sebou.
    Popisky proto jdou textem.
    """
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem()

    payload, _ = await _priprav_a_ozdob(cog, Krmivo("holka", KANAL, "redgifs", "Holka dne"))
    assert "embed" not in payload


@pytest.mark.asyncio
async def test_prispevek_uvadi_kategorii_tvurce_i_zajimavost():
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem()

    payload, _ = await _priprav_a_ozdob(cog, Krmivo("holka", KANAL, "redgifs", "Holka dne"))
    text = payload["content"]

    assert "Holka dne" in text
    assert "Boobs" in text
    assert "nekdo" in text
    assert "ověřený tvůrce" in text
    assert "Lidské oko nikdy neroste." in text


@pytest.mark.asyncio
async def test_bez_databaze_se_cislo_nevymysli():
    """
    Bez DB vrací `dalsi_poradi` nulu. Vymyslet si číslo by bylo horší než ho
    neuvést — dvakrát stejné číslo mate víc než žádné.
    """
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem()

    payload, _ = await _priprav_a_ozdob(cog, Krmivo("holka", KANAL, "redgifs", "Holka dne"))
    prvni_radek = payload["content"].splitlines()[0]
    assert "#" not in prvni_radek.replace("##", "")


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
