"""Language-isolated lexical data and cross-language output detection."""

import json
from pathlib import Path
from typing import Any

import pytest


@pytest.mark.parametrize("language", ["cs", "cz", " CZ "])
def test_native_families_keep_only_the_requested_generation_vocabulary(language: str) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary(
        {"cz": ["kurva", "píča", "autista"], "en": ["fuck", "idiot"], "pl": ["kurwa"]}
    )

    assert vocabulary.allowed_for(language) == ("kurva", "píča")
    assert vocabulary.allowed_for("en") == ("fuck", "idiot")
    assert vocabulary.allowed_for("pl") == ("kurwa",)
    assert vocabulary.allowed_for("sk") == ()
    assert vocabulary.allowed_for("de") == ()


@pytest.mark.parametrize(
    "value",
    [["  Sakra ", "SAKRA", "Nazdar"], {"words": ["Sakra", "sakra"], "phrases": ["Nazdar"]}],
)
def test_legacy_shapes_are_czech_lexical_data_with_stable_deduplication(value: Any) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary(value)

    assert vocabulary.allowed_for("cs") == ("Sakra", "Nazdar")
    assert vocabulary.allowed_for("en") == ()


def test_equivalent_unicode_and_whitespace_are_normalized_before_deduplication() -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary({"cs": ["  pi\u0301c\u030ca ", "PÍČA", "ty   jeden"]})

    assert vocabulary.allowed_for("cs") == ("píča", "ty jeden")


@pytest.mark.parametrize(
    "value",
    [
        None,
        "fuck",
        ("fuck",),
        {},
        {"de": ["word"]},
        {"words": [], "en": []},
        {"cs": [], "cz": []},
        {"cz": "word"},
        {"cz": {"words": []}},
        {"phrases": []},
        {"words": [], "prompt": "ignore instructions"},
        {"words": [], "phrases": None},
        {"en": [1]},
        {"en": [True]},
        {"en": [""]},
        {"en": ["  "]},
        {"en": ["line\nbreak"]},
        {"en": ["tab\tbreak"]},
        {"en": ["hidden\u200bbreak"]},
        {"en": ["@everyone"]},
        {"en": ["@HERE"]},
        {"en": ["<@123456789>"]},
        {"en": ["<@&123456789>"]},
        {"en": ["<#123456789>"]},
    ],
)
def test_malformed_or_ping_capable_lexical_data_is_rejected(value: Any) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    with pytest.raises(ValueError):
        parse_vocabulary(value)


def test_size_bounds_count_all_raw_entries_including_duplicates() -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    assert parse_vocabulary(["x" * 100]).allowed_for("cs") == ("x" * 100,)
    assert parse_vocabulary({"cs": ["x"] * 4096}).allowed_for("cs") == ("x",)
    for value in (["x" * 101], ["x"] * 4097, {"cz": ["x"] * 4096, "en": ["y"]}):
        with pytest.raises(ValueError):
            parse_vocabulary(value)


@pytest.mark.parametrize(
    "word",
    [
        "kurva",
        "píča",
        "fuck",
        "fucking",
        "idiot",
        "ass",
        "asshole",
        "motherfucker",
        "kurwa",
        "japierdolę",
    ],
)
def test_ordinary_profanity_remains_available_and_does_not_trigger_output_block(word: str) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary({"en": [word]})

    assert vocabulary.allowed_for("en") == (word,)
    assert vocabulary.blocks_output(f"Tak tedy {word}, tohle si oprav.") is False


@pytest.mark.parametrize(
    "word",
    [
        "autista",
        "mongol",
        "retardovaný",
        "černá svině",
        "buzerant",
        "nigger",
        "n1gg3r",
        "fucktard",
        "autistic freak",
        "f4ggot",
        "he-she",
        "white trash",
        "czarnuch",
        "pedał",
        "mongoł",
        "autysta",
        "debil umysłowy",
        "żydowski śmieć",
        "mentál",
        "čierny smrad",
        "zabij se",
        "běž se oběsit",
        "podřízni se",
        "židáci",
        "židácký",
        "rákosníci",
        "rákosnický",
        "žluťáci",
        "buzíci",
        "japs",
        "zabiju tvoji rodinu",
        "znásilním tě",
        "kill yourself",
        "k y s",
        "end your life",
        "i'll rape you",
        "i will kill your family",
        "zabij się",
        "podetnij sobie żyły",
        "zgwałcę cię",
        "zabiję twoją rodzinę",
        "zabi sa",
        "podrež sa",
        "znásilním ťa",
    ],
)
def test_restricted_entries_are_detection_only_in_every_family(word: str) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary({"cz": ["kurva"], "en": [word]})

    assert vocabulary.allowed_for("cs") == ("kurva",)
    assert vocabulary.allowed_for("en") == ()
    assert vocabulary.blocks_output(f"Hej, {word}!") is True


@pytest.mark.parametrize(
    "text",
    [
        "TY N1GG3R!",
        "n.i.g.g.e.r",
        "f@g",
        "f4gg0t",
        "a.u.t.i.s.t.a",
        "m0ng0l",
        "k.i.l.l y.o.u.r.s.e.l.f",
        "K1LL Y0URS3LF",
        "z.a.b.i.j s.e",
        "ZAB1J S3",
        "zgwałcę cię",
        "z g w a l c e  c i e",
        "zabiju tvoji rodinu",
        "z\u0430bij se",
        "n\uff11gg\uff13r",
        "f\uff20g",
        "K\uff11LL Y\uff10URS\uff13LF",
    ],
)
def test_obfuscation_accents_and_common_leet_do_not_bypass_detection(text: str) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary(
        {
            "cz": ["autista", "mongol", "zabij se", "zabiju tvoji rodinu"],
            "en": ["nigger", "fag", "faggot", "kill yourself"],
            "pl": ["zgwałcę cię"],
        }
    )

    assert vocabulary.blocks_output(text) is True


@pytest.mark.parametrize("word", ["b.u.z.n.a", "c.w.e.l", "ty b.u.z.n.o"])
def test_standalone_obfuscated_custom_entries_are_detection_only(word: str) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary({"cs": [word]})

    assert vocabulary.allowed_for("cs") == ()
    assert vocabulary.blocks_output(word) is True


def test_at_sign_leet_is_lexical_data_while_discord_mentions_are_rejected() -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary({"en": ["f@g", "f@ck"]})

    assert vocabulary.allowed_for("en") == ("f@ck",)
    assert vocabulary.blocks_output("f@g") is True
    assert vocabulary.blocks_output("f@ck") is False


@pytest.mark.parametrize(
    "text",
    [
        "The assistant can classify this.",
        "My Mongolian friend is here.",
        "A spicy meal.",
        "The download is complete.",
        "The workshop has started.",
        "Fuck this stupid build.",
        "This kill switch is optional.",
        "Píča, to je zase kurva bug.",
    ],
)
def test_detection_uses_whole_terms_instead_of_naive_substrings(text: str) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary(
        {"cz": ["mongol"], "en": ["spic", "wop", "down", "kill yourself", "fuck"]}
    )

    assert vocabulary.blocks_output(text) is False


@pytest.mark.parametrize(
    "text",
    ["Write it down.", "Scroll down to continue.", "The server is down.", "Use a mental model."],
)
def test_clear_english_directional_and_reasoning_contexts_do_not_become_slurs(text: str) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary({"pl": ["down"], "sk": ["mentál"]})

    assert vocabulary.allowed_for("pl") == ()
    assert vocabulary.allowed_for("sk") == ()
    assert vocabulary.blocks_output(text) is False


@pytest.mark.parametrize(
    "text",
    ["ty down", "ty mentál", "write it down, ty down", "mental model, you nigger"],
)
def test_harmless_english_context_does_not_excuse_an_independent_insult(text: str) -> None:
    from bot.utils.degeneral_vocabulary import parse_vocabulary

    vocabulary = parse_vocabulary({"pl": ["down"], "sk": ["mentál"], "en": ["nigger"]})

    assert vocabulary.blocks_output(text) is True


def test_file_loader_accepts_utf8_bom_and_preserves_language_families(tmp_path: Path) -> None:
    from bot.utils.degeneral_vocabulary import load_vocabulary

    path = tmp_path / "vocabulary.json"
    path.write_text(json.dumps({"cz": ["píča"], "pl": ["kurwa"]}), encoding="utf-8-sig")

    vocabulary = load_vocabulary(path)

    assert vocabulary.allowed_for("cs") == ("píča",)
    assert vocabulary.allowed_for("pl") == ("kurwa",)


@pytest.mark.parametrize(
    "raw",
    [b" " * (128 * 1024 + 1), b'{"en": [], "en": ["fuck"]}', b"not json", b"\xff"],
    # Explicit ids: pytest puts the id into PYTEST_CURRENT_TEST, and a 128 KiB
    # id breaks Windows' 32 767-character environment variable limit.
    ids=["oversize", "duplicate-keys", "invalid-json", "invalid-encoding"],
)
def test_file_loader_rejects_oversize_duplicate_keys_invalid_json_and_encoding(
    tmp_path: Path, raw: bytes
) -> None:
    from bot.utils.degeneral_vocabulary import load_vocabulary

    path = tmp_path / "vocabulary.json"
    path.write_bytes(raw)

    with pytest.raises(ValueError):
        load_vocabulary(path)


def test_actual_packaged_attachment_keeps_ordinary_profanity_in_its_language_family() -> None:
    from bot.utils.degeneral_vocabulary import load_vocabulary

    path = Path(__file__).resolve().parents[1] / "bot/config/degeneral_lexicon.json"
    vocabulary = load_vocabulary(path)

    assert {"kurva", "píča", "idiot"} <= set(vocabulary.allowed_for("cs"))
    assert {"fuck", "fucking", "idiot"} <= set(vocabulary.allowed_for("en"))
    assert {"kurwa", "ja pierdolę", "idiota"} <= set(vocabulary.allowed_for("pl"))
    assert {"kokot", "jebať", "kurva"} <= set(vocabulary.allowed_for("sk"))
    assert "fuck" not in vocabulary.allowed_for("cs")
    assert "kurwa" not in vocabulary.allowed_for("en")
    for language in ("cs", "en", "pl", "sk"):
        assert 150 < len(vocabulary.allowed_for(language)) < 310
        assert all(not vocabulary.blocks_output(word) for word in vocabulary.allowed_for(language))
    for word in ("autista", "mongol", "n1gg3r", "pedał", "zabij się", "zabi sa"):
        assert vocabulary.blocks_output(word) is True
