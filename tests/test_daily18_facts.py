from random import Random

import pytest

from bot.utils.daily18_facts import formatuj_fakt, vyber_wikimedia_fakt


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


def test_cely_cesky_fakt_obsahuje_konkretni_zdroj():
    payload = {"events": [_event("Nastalo úplné zatmění Slunce pozorovatelné v Evropě.")]}
    fact = vyber_wikimedia_fakt(payload, set(), Random(1))
    assert fact is not None
    value = formatuj_fakt(fact)
    assert value.startswith("**1999:** Nastalo úplné zatmění Slunce")
    assert "[Ověřit na Wikipedii](https://cs.wikipedia.org/wiki/" in value
    assert "CC BY-SA" in value


def test_nesouvisejici_stranka_se_nepouzije_jako_overeni():
    payload = {"events": [_event("V Brně vystoupil Buffalo Bill.", title="Brno")]}
    assert vyber_wikimedia_fakt(payload, set(), Random(1)) is None


def test_pochmurny_nebo_prilis_dlouhy_fakt_se_neorezava():
    war = _event("Začala válka a při bombardování zemřely stovky lidí.", title="Válka")
    long = _event("Zatmění Slunce " + "bylo pozorováno " * 100, title="Zatmění Slunce")
    assert vyber_wikimedia_fakt({"events": [war, long]}, set(), Random(1)) is None


def test_videny_fakt_se_neopakuje():
    event = _event("Nastalo úplné zatmění Slunce.")
    first = vyber_wikimedia_fakt({"events": [event]}, set(), Random(1))
    assert first is not None
    assert vyber_wikimedia_fakt({"events": [event]}, {first.key}, Random(1)) is None


def test_normalizuje_mezery_a_doplni_koncovou_tecku():
    fact = vyber_wikimedia_fakt(
        {"events": [_event("  Zatmění\n Slunce  bylo\tpozorováno  ")]}, set(), Random(1)
    )
    assert fact is not None
    assert fact.text == "Zatmění Slunce bylo pozorováno."


def test_nebezpecny_nebo_neuplny_odkaz_se_neprijme():
    http = _event(
        "Nastalo úplné zatmění Slunce.", url="http://cs.wikipedia.org/wiki/Zatmění_Slunce"
    )
    foreign = _event(
        "Nastalo úplné zatmění Slunce.", url="https://example.test/wiki/Zatmění_Slunce"
    )
    missing_path = _event("Nastalo úplné zatmění Slunce.", url="https://cs.wikipedia.org/")
    assert vyber_wikimedia_fakt({"events": [http, foreign, missing_path]}, set(), Random(1)) is None


@pytest.mark.parametrize(
    "url",
    [
        "https://en.wikipedia.org/wiki/Solar_eclipse",
        "https://commons.wikipedia.org/wiki/Solar_eclipse",
        "https://m.cs.wikipedia.org/wiki/Zatmění_Slunce",
    ],
)
def test_jazykove_nebo_jine_wikimedia_subdomeny_nejsou_zdrojem(url):
    event = _event("Nastalo úplné zatmění Slunce.", url=url)
    assert vyber_wikimedia_fakt({"events": [event]}, set(), Random(1)) is None


@pytest.mark.parametrize(
    "topic",
    [
        "attack",
        "murder",
        "killed",
        "executed",
        "dead",
        "death",
        "deaths",
        "accident",
        "accidents",
        "crash",
        "disaster",
        "conflict",
        "conflicts",
        "war",
        "wars",
        "illness",
        "illnesses",
        "crime",
        "crimes",
        "útok",
        "vražda",
        "zabiti",
        "popraven",
        "úmrtí",
        "nehoda",
        "havárie",
        "katastrofa",
        "konflikt",
        "válka",
        "války",
        "nemoc",
        "nemoci",
        "zločin",
        "zločiny",
    ],
)
def test_pochmurna_tematika_se_zahodi_i_kdyz_ma_vedecke_skore(topic):
    event = _event(f"Po události {topic} astronomové sledovali zatmění Slunce.")
    assert vyber_wikimedia_fakt({"events": [event]}, set(), Random(1)) is None


def test_nevinne_delssi_slovo_neni_omylny_pochmurny_koren():
    event = _event("Skilled astronomové sledovali zatmění Slunce.")
    assert vyber_wikimedia_fakt({"events": [event]}, set(), Random(1)) is not None


def test_stopwords_v_titulku_nejsou_smyluplne_overeni():
    event = _event(
        "The of a zatmění Slunce byla zajímavá.",
        title="The Of A Science",
        url="https://cs.wikipedia.org/wiki/Science",
    )
    assert vyber_wikimedia_fakt({"events": [event]}, set(), Random(1)) is None


def test_bezne_ceske_stopwords_v_titulku_nejsou_smyluplne_overeni():
    event = _event(
        "Byla bylo byly jsou jako který která které zatmění Slunce.",
        title="Byla Bylo Byly Jsou Jako Který Která Které",
        url="https://cs.wikipedia.org/wiki/Slovo",
    )
    assert vyber_wikimedia_fakt({"events": [event]}, set(), Random(1)) is None


def test_vybira_i_ze_skore_tesne_pod_nejlepsim():
    science = _event("Při zatmění Slunce astronomové sledovali magnetické pole.")
    culture = _event(
        "Zatmění Slunce inspirovalo novou kulturní výstavu.",
        title="Zatmění Slunce",
        url="https://cs.wikipedia.org/wiki/Zatmění_Slunce",
    )
    fact = vyber_wikimedia_fakt({"events": [science, culture]}, set(), Random(1))
    assert fact is not None
    assert fact.text in {
        "Při zatmění Slunce astronomové sledovali magnetické pole.",
        "Zatmění Slunce inspirovalo novou kulturní výstavu.",
    }


@pytest.mark.parametrize(
    "topic",
    ["Pornografický", "erotická", "sexuální", "pornographic", "erotic", "sexual"],
)
def test_sexualni_nebo_pornograficka_tematika_se_zahodi_i_kdyz_ma_vedecke_skore(topic):
    event = _event(f"{topic} film mel kulturni premieru a astronomove sledovali zatmeni Slunce.")
    assert vyber_wikimedia_fakt({"events": [event]}, set(), Random(1)) is None


@pytest.mark.parametrize(
    "topic",
    ["porn", "porna", "pornem", "pornu", "erotika", "sex", "sexem", "sexi", "sexu", "sexy"],
)
def test_prime_nevhodne_tokeny_se_zahodi_i_kdyz_maji_kulturni_skore(topic):
    event = _event(f"{topic} byl soucasti kulturni premiery zatmeni Slunce.")
    assert vyber_wikimedia_fakt({"events": [event]}, set(), Random(1)) is None


@pytest.mark.parametrize("benigni_token", ["Sexstant", "Sussex"])
def test_benigni_slovo_obsahujici_sex_neni_nevhodny_token(benigni_token):
    event = _event(
        f"{benigni_token} pomohl astronomum pozorovat zatmeni Slunce.",
        title=f"{benigni_token} a zatmeni Slunce",
    )
    assert vyber_wikimedia_fakt({"events": [event]}, set(), Random(1)) is not None


def test_bezpecny_neutralni_fakt_bez_preferovaneho_tematu_se_muze_vybrat():
    event = _event(
        "Festival v Brne zacal.",
        title="Festival v Brne",
        url="https://cs.wikipedia.org/wiki/Festival_v_Brne",
    )

    fact = vyber_wikimedia_fakt({"events": [event]}, set(), Random(1))

    assert fact is not None
    assert fact.text == "Festival v Brne zacal."


def test_neutralni_fakt_nevyhraje_nad_lepe_hodnocenym_kandidatem():
    preferred = _event(
        "Astronomie biologie chemie fyzika zaznamenaly zatmeni Slunce.",
        title="Astronomie biologie chemie fyzika zatmeni Slunce",
    )
    neutral = _event(
        "Festival v Brne zacal.",
        title="Festival v Brne",
        url="https://cs.wikipedia.org/wiki/Festival_v_Brne",
    )

    fact = vyber_wikimedia_fakt({"events": [preferred, neutral]}, set(), Random(1))

    assert fact is not None
    assert fact.text == "Astronomie biologie chemie fyzika zaznamenaly zatmeni Slunce."
