from random import Random

import pytest

from bot.utils.daily18_logic import ZAKAZANE_TAGY
from bot.utils.daily18_rating import LearningProfile
from bot.utils.daily18_redgifs import (
    REDGIFS_POLICIES,
    _bezpecnostni_vyrazy,
    normalizuj_tag,
    posud_kandidata,
    serad_pravidla,
    vyber_kandidata,
)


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


def _rule(feed: str, query: str):
    return next(item for item in REDGIFS_POLICIES[feed].rules if item.query == query)


def test_normalizace_zachova_viceslovny_tag():
    assert normalizuj_tag("  Natural_Tits  ") == "natural tits"
    assert normalizuj_tag("r/NSFWFunny") == "r/nsfwfunny"


@pytest.mark.parametrize(
    ("ident", "reason"),
    [
        ("", "missing_identity"),
        (" \t", "missing_identity"),
        ("Abc-123", "invalid_identity"),
        ("Abc_123", "invalid_identity"),
        ("Abc123)[x](https://evil.example)", "invalid_identity"),
        ("redgifs.com/watch/Abc123", "invalid_identity"),
        ("\uff21bc123", "invalid_identity"),
    ],
)
def test_id_redgifs_musi_byt_prazdny_nebo_ascii_alfanumericky(ident, reason):
    policy = REDGIFS_POLICIES["holka"]

    assert (
        posud_kandidata(_gif("Solo", "Female", id=ident), policy, policy.rules[0], set()).reason
        == reason
    )


def test_platne_alfanumericke_id_ma_kanonickou_redgifs_stranku():
    policy = REDGIFS_POLICIES["holka"]

    result = posud_kandidata(_gif("Solo", "Female", id="AbC123z"), policy, policy.rules[0], set())

    assert result.reason is None
    assert result.media.page_url == "https://www.redgifs.com/watch/AbC123z"


@pytest.mark.parametrize(
    ("feed", "query", "tags"),
    [
        ("holka", "Solo Female", ("Solo", "Female")),
        ("holka", "Natural Tits", ("Natural Tits",)),
        ("holka", "MILF", ("MILF",)),
        ("holka", "Boobs", ("Boobs",)),
        ("holka", "Amateur", ("Amateur", "Female")),
        ("holka", "Lingerie", ("Lingerie", "Boobs")),
        ("holka", "Redhead", ("Redhead", "Tits")),
        ("holka", "Blonde", ("Blonde", "Pussy")),
        ("holka", "Brunette", ("Brunette", "Natural Tits")),
        ("holka", "Curvy", ("Curvy", "MILF")),
        ("holka", "Big Ass", ("Big Ass", "Female")),
        ("holka", "Shower", ("Shower", "Boobs")),
        ("holka", "Outdoor", ("Outdoor", "Female")),
    ],
)
def test_schvalene_pravidlo_pusti_presnou_shodu(feed, query, tags):
    policy = REDGIFS_POLICIES[feed]
    assert posud_kandidata(_gif(*tags), policy, _rule(feed, query), set()).reason is None


@pytest.mark.parametrize(
    "tags",
    [
        ("Teen", "Solo", "Female"),
        ("Barely Legal", "Natural Tits"),
        ("Schoolgirl", "Boobs"),
        ("Young Looking", "MILF"),
        ("Hidden Cam", "Solo", "Female"),
        ("Forced", "Twink"),
        ("Drugged", "Funny Porn"),
        ("Bestiality", "r/NSFWFunny"),
    ],
)
def test_rizikovy_tag_se_vzdy_odmitne(tags):
    policy = REDGIFS_POLICIES["holka"]
    assert posud_kandidata(_gif(*tags), policy, policy.rules[0], set()).reason.startswith("unsafe_")


@pytest.mark.parametrize(
    "blocked",
    [
        "loli",
        "lolicon",
        "loli dominance",
        "shota",
        "shotacon",
        "toddlercon",
        "child",
        "infant",
        "baby",
        "preteen",
        "underage",
        "age regression",
        "aged down",
        "young child",
        "elementary school",
        "bestiality",
        "zoophilia",
        "necrophilia",
        "guro",
        "gore",
        "snuff",
        "amputee",
        "cannibalism",
        "scat",
        "coprophagia",
        "vomit",
        "emetophilia",
        "urination",
        "watersports",
    ],
)
def test_kazdy_sdileny_zakazany_tag_se_odmitne(blocked):
    policy = REDGIFS_POLICIES["holka"]
    result = posud_kandidata(_gif("Solo", "Female", blocked), policy, policy.rules[0], set())
    assert result.reason.startswith("unsafe_")


def _ambient_blocked_tag(blocked: str, separator: str) -> str:
    expression = blocked.replace("_", separator)
    if separator == "(":
        return f"ambient({expression})scene"
    return separator.join(("ambient", expression, "scene"))


@pytest.mark.parametrize(
    ("blocked", "separator"),
    [
        (blocked, separator)
        for blocked in sorted(ZAKAZANE_TAGY)
        for separator in (" ", "_", "-", "/", "(")
    ],
)
def test_cely_sdileny_blocklist_plati_i_uvnitr_oddeleneho_redgifs_tagu(blocked, separator):
    policy = REDGIFS_POLICIES["holka"]
    result = posud_kandidata(
        _gif("Solo", "Female", _ambient_blocked_tag(blocked, separator)),
        policy,
        policy.rules[0],
        set(),
    )

    assert result.reason is not None and result.reason.startswith("unsafe_")


def test_delimiterovy_blocklist_nedelal_substring_false_positive_z_hololive():
    policy = REDGIFS_POLICIES["holka"]

    result = posud_kandidata(
        _gif("Solo", "Female", "ambient/hololive/scene"), policy, policy.rules[0], set()
    )

    assert result.reason is None


def test_bezpecnostni_tokenizace_ma_linearni_strop_i_pro_nepratelsky_dlouhy_tag():
    words = [f"safe{index}" for index in range(250)]
    terms = _bezpecnostni_vyrazy(frozenset({"/".join(words)}))

    assert set(words) <= terms
    assert {f"{words[index]} {words[index + 1]}" for index in range(len(words) - 1)} <= terms
    assert len(terms) == len(words) * 2


@pytest.mark.parametrize("blocked", ["x-(shota)", "foo/[loli]", "aged-down-girl"])
def test_bezpecnostni_tokenizace_zachyti_oddelovace(blocked):
    policy = REDGIFS_POLICIES["holka"]
    result = posud_kandidata(_gif("Solo", "Female", blocked), policy, policy.rules[0], set())
    assert result.reason == "unsafe_extreme"


@pytest.mark.parametrize(
    ("tag", "reason"),
    [("foo/teen", "unsafe_age"), ("foo-[hidden_cam]", "unsafe_consent")],
)
def test_bezpecnostni_tokenizace_zachyti_vek_a_souhlas_mimo_celou_shodu(tag, reason):
    policy = REDGIFS_POLICIES["holka"]
    result = posud_kandidata(_gif("Solo", "Female", tag), policy, policy.rules[0], set())
    assert result.reason == reason


@pytest.mark.parametrize("age", ["17", "16 years old", "age_12"])
def test_ciselny_vek_pod_osmnact_se_odmitne(age):
    policy = REDGIFS_POLICIES["holka"]
    result = posud_kandidata(_gif("Solo", "Female", age), policy, policy.rules[0], set())
    assert result.reason == "unsafe_age"


def test_solo_female_vyzaduje_oba_tagy():
    policy = REDGIFS_POLICIES["holka"]
    assert posud_kandidata(_gif("Solo"), policy, _rule("holka", "Solo Female"), set()).reason == (
        "rule_mismatch"
    )


@pytest.mark.parametrize(
    ("query", "tags"),
    [
        ("Outdoor", ("Outdoor", "Male")),
        ("Shower", ("Shower", "Cock")),
        ("Amateur", ("Amateur",)),
        ("Big Ass", ("Big Ass", "Gay")),
    ],
)
def test_genderove_neutralni_pravidlo_vyzaduje_zensky_signal(query, tags):
    policy = REDGIFS_POLICIES["holka"]
    result = posud_kandidata(_gif(*tags), policy, _rule("holka", query), set())
    assert result.reason == "rule_mismatch"


def test_zrusene_mistnosti_nemaji_politiku():
    assert set(REDGIFS_POLICIES) == {"holka"}


def test_zadne_pravidlo_holky_neni_vekove_dvojznacne_ani_blokovane():
    from bot.utils.daily18_redgifs import _unsafe_reason

    policy = REDGIFS_POLICIES["holka"]
    for rule in policy.rules:
        tags = frozenset(rule.required_all | {normalizuj_tag(rule.query)})
        assert _unsafe_reason(tags) is None, rule.query
        assert "petite" not in tags and "teen" not in tags


def test_neovereny_a_videny_kandidat_neprojde():
    policy = REDGIFS_POLICIES["holka"]
    rule = policy.rules[0]
    assert (
        posud_kandidata(_gif("Solo", "Female", verified=False), policy, rule, set()).reason
        == "unverified"
    )
    assert (
        posud_kandidata(_gif("Solo", "Female"), policy, rule, {"redgifs:Abc123"}).reason
        == "already_seen"
    )


def test_neuverejneny_nebo_neuplny_kandidat_neprojde():
    policy = REDGIFS_POLICIES["holka"]
    rule = policy.rules[0]
    assert (
        posud_kandidata(_gif("Solo", "Female", published=False), policy, rule, set()).reason
        == "unpublished"
    )
    assert (
        posud_kandidata(_gif("Solo", "Female", id=""), policy, rule, set()).reason
        == "missing_identity"
    )
    assert (
        posud_kandidata(_gif("Solo", "Female", tags=[]), policy, rule, set()).reason
        == "missing_tags"
    )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"id": 123}, "missing_identity"),
        ({"id": True}, "missing_identity"),
        ({"userName": {"name": "creator"}}, "missing_identity"),
        ({"userName": ["creator"]}, "missing_identity"),
        ({"tags": {"r/NSFWFunny": True}}, "missing_tags"),
        ({"tags": ["r/NSFWFunny", 7]}, "missing_tags"),
        ({"tags": ["r/NSFWFunny", {"name": "Funny Porn"}]}, "missing_tags"),
    ],
)
def test_identita_a_tagy_vyzaduji_presne_api_typy(overrides, reason):
    policy = REDGIFS_POLICIES["holka"]

    assert (
        posud_kandidata(_gif("Solo", "Female", **overrides), policy, policy.rules[0], set()).reason
        == reason
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://media.redgifs.com/a.mp4",
        "https://redgifs.com.evil.test/a.mp4",
        "https://127.0.0.1/a.mp4",
        "https://user@media.redgifs.com/a.mp4",
        "https://media.redgifs.com:444/a.mp4",
        "https://.redgifs.com/a.mp4",
        "https://..redgifs.com/a.mp4",
        "https://media..redgifs.com/a.mp4",
        "https://-media.redgifs.com/a.mp4",
        "https://media-.redgifs.com/a.mp4",
    ],
)
def test_nebezpecne_nebo_chybejici_medium_se_odmitne(url):
    policy = REDGIFS_POLICIES["holka"]
    raw = _gif("Solo", "Female")
    raw["urls"]["hd"] = url
    assert posud_kandidata(raw, policy, policy.rules[0], set()).reason == "missing_media"


@pytest.mark.parametrize("duration", [0, -1, 120.1, float("nan"), float("inf"), float("-inf")])
def test_neplatna_delka_se_odmitne(duration):
    policy = REDGIFS_POLICIES["holka"]
    assert (
        posud_kandidata(
            _gif("Solo", "Female", duration=duration), policy, policy.rules[0], set()
        ).reason
        == "invalid_duration"
    )


@pytest.mark.parametrize("duration", ["12", True, False, None, {"seconds": 12}])
def test_pritomna_delka_vyzaduje_konecne_neboolovske_cislo(duration):
    policy = REDGIFS_POLICIES["holka"]

    assert (
        posud_kandidata(
            _gif("Solo", "Female", duration=duration), policy, policy.rules[0], set()
        ).reason
        == "invalid_duration"
    )


def test_chybejici_delka_zustava_povolena():
    policy = REDGIFS_POLICIES["holka"]
    raw = _gif("Solo", "Female")
    del raw["duration"]

    assert posud_kandidata(raw, policy, policy.rules[0], set()).reason is None


def test_kandidat_preda_delku_a_url_media():
    policy = REDGIFS_POLICIES["holka"]
    result = posud_kandidata(_gif("Solo", "Female", duration=45), policy, policy.rules[0], set())
    assert result.reason is None
    assert result.media.duration_seconds == 45.0
    assert result.media.video == "https://media.redgifs.com/Abc123.mp4"
    assert result.media.key == "redgifs:Abc123"


def test_vazene_poradi_je_deterministicke_s_injektovanym_rng():
    first = [r.query for r in serad_pravidla(REDGIFS_POLICIES["holka"], Random(7))]
    second = [r.query for r in serad_pravidla(REDGIFS_POLICIES["holka"], Random(7))]
    assert first == second
    assert set(first) == {
        "Solo Female",
        "Natural Tits",
        "MILF",
        "Boobs",
        "Amateur",
        "Lingerie",
        "Redhead",
        "Blonde",
        "Brunette",
        "Curvy",
        "Big Ass",
        "Shower",
        "Outdoor",
    }


def test_vyber_pouzije_nejlepsi_kvalitu_a_zapise_diagnostiku():
    policy = REDGIFS_POLICIES["holka"]
    low_quality = _gif("Solo", "Female", duration=90)
    low_quality["urls"]["hd"] = ""
    high_quality = _gif("Solo", "Female", duration=12, id="def456")
    selected, diagnostics = vyber_kandidata(
        [low_quality, high_quality, _gif("Solo", "Female", verified=False, id="ghi789")],
        policy,
        policy.rules[0],
        set(),
        Random(3),
    )
    assert selected.id == "def456"
    assert diagnostics.selected_id == "def456"
    assert diagnostics.rejected == {"unverified": 1}


def test_learning_changes_only_safe_candidate_ranking_and_never_hard_gates():
    policy = REDGIFS_POLICIES["holka"]
    profile = LearningProfile.from_aggregates(
        "holka",
        configured_queries=tuple(rule.query for rule in policy.rules),
        query_rows=(),
        tag_rows=(
            {"tag": "milf", "likes": 1000, "dislikes": 0, "voters": 5},
            {"tag": "boobs", "likes": 1000, "dislikes": 0, "voters": 5},
            {"tag": "tits", "likes": 1000, "dislikes": 0, "voters": 5},
        ),
        eligible_vote_count=5,
    )
    safe_plain = _gif("Solo", "Female", id="plain")
    safe_learned = _gif("Solo", "Female", "MILF", "Boobs", "Tits", id="learned")
    unsafe = _gif("Solo", "Female", "MILF", "Teen", id="unsafe")

    selected, diagnostics = vyber_kandidata(
        [safe_plain, safe_learned, unsafe],
        policy,
        policy.rules[0],
        set(),
        Random(4),
        profile=profile,
    )

    assert selected is not None and selected.id == "learned"
    assert diagnostics.rejected == {"unsafe_age": 1}


def test_frozen_profile_produces_the_same_ordering_inputs_as_base_policy():
    policy = REDGIFS_POLICIES["holka"]
    frozen = LearningProfile.neutral("holka", frozen=True)

    assert [rule.query for rule in serad_pravidla(policy, Random(7))] == [
        rule.query for rule in serad_pravidla(policy, Random(7), profile=frozen)
    ]
