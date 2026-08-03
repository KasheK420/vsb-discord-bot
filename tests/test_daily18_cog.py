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
# Testuje se, protože se to třikrát předělávalo. Discord **nedovolí botovi
# vložit video do embedu** — pole `video` z odeslané zprávy zahodí a vrátí jen
# `title`, `color` a `type` (ověřeno odesláním). GIF ale obrázek je, a obrázek
# do embedu patří. Odtud převod.
# --------------------------------------------------------------------------- #


class _SluzbaSVideem:
    """Zdroj, který vrátí video a umí (nebo neumí) z něj udělat GIF."""

    def __init__(self, gif: bytes | None = b"GIF89a"):
        self._gif = gif
        self.stahovano = 0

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

    async def stahni(self, _url, limit_mb=40.0):
        self.stahovano += 1
        return b"mp4data"

    async def video_na_gif(self, _data):
        return self._gif

    async def fakt(self):
        return "Lidské oko nikdy neroste."


async def _priprav_a_ozdob(cog, krmivo):
    payload, klic = await cog._priprav(krmivo, set())
    await cog._ozdob(payload, krmivo, None)
    return payload, klic


@pytest.mark.asyncio
async def test_gif_je_uvnitr_embedu():
    """
    O tohle šlo celou dobu. Příloha poslaná vedle embedu se vykreslí jako
    samostatný blok; `attachment://` v `set_image` ji dostane dovnitř rámečku.
    """
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem()

    payload, klic = await _priprav_a_ozdob(cog, Krmivo("holka", KANAL, "redgifs", "Holka dne"))

    # Jméno souboru podle krmiva — "Holka dne" s přílohou sranda.gif vypadá
    # jako omyl a v Discordu je ten název vidět.
    assert payload["embed"].image.url == "attachment://holka.gif"
    assert payload["file"].filename == "holka.gif"
    assert klic == "redgifs:abc123"


@pytest.mark.asyncio
async def test_kdyz_prevod_selze_zbyde_staticky_nahled():
    """
    ffmpeg může selhat a video může být moc velké. Rámeček pak vypadá stejně,
    jen se nehýbe — rozhodně se nepošle prázdný embed ani holý odkaz.
    """
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem(gif=None)

    payload, _ = await _priprav_a_ozdob(cog, Krmivo("holka", KANAL, "redgifs", "Holka dne"))

    assert "file" not in payload
    emb = payload["embed"]
    assert emb.image.url == "https://media.redgifs.com/Abc-poster.jpg"
    assert "Přehrát" in (emb.description or "")


@pytest.mark.asyncio
async def test_embed_nese_cislo_kategorii_tvurce_i_zajimavost():
    """Kvůli tomu se vůbec dělal vlastní embed místo Discordího."""
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem()

    payload, _ = await _priprav_a_ozdob(cog, Krmivo("holka", KANAL, "redgifs", "Holka dne"))
    emb = payload["embed"]
    pole = {f.name: f.value for f in emb.fields}

    assert "Holka dne" in emb.title
    assert pole["Kategorie"] == "Boobs"
    assert "nekdo" in pole["Tvůrce"]
    assert pole["💡 Věděli jste?"] == "Lidské oko nikdy neroste."
    assert emb.url == "https://www.redgifs.com/watch/abc123"


@pytest.mark.asyncio
async def test_bez_databaze_se_cislo_nevymysli():
    """
    Bez DB vrací `dalsi_poradi` nulu. Vymyslet si číslo by bylo horší než ho
    neuvést — dvakrát stejné číslo mate víc než žádné.
    """
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service = _SluzbaSVideem()

    payload, _ = await _priprav_a_ozdob(cog, Krmivo("holka", KANAL, "redgifs", "Holka dne"))
    assert "#" not in payload["embed"].title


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
