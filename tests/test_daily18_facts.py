from random import Random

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
