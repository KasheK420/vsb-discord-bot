"""Deterministic language selection for the four Degeneral lexicons."""

import pytest


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (None, None),
        ("", None),
        (" cz ", "cs"),
        ("CS-cz", "cs"),
        ("en_US", "en"),
        ("PL-pl", "pl"),
        ("sk", "sk"),
        ("fr", None),
        ("english", None),
    ],
)
def test_normalize_accepts_supported_language_codes(code: str | None, expected: str | None) -> None:
    from bot.utils.degeneral_language import normalize_degeneral_language

    assert normalize_degeneral_language(code) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Můžeš mi prosím říct, proč to pořád nefunguje?", "cs"),
        ("Muzes mi prosim rict, proc to porad nefunguje?", "cs"),
        ("Jsem doma a ted potrebuju pomoc s tim pocitacem.", "cs"),
        ("Dneska jdu na pivo s kamarady.", "cs"),
        ("This is a clear English message and I need help with my computer.", "en"),
        ("Can you please explain why this does not work?", "en"),
        ("Czy możesz mi pomóc z tym błędem? Nie wiem, co robić.", "pl"),
        ("Czy mozesz mi pomoc z tym bledem? Nie wiem, co robic.", "pl"),
        ("To jest zwykla polska wiadomosc bez polskich znakow.", "pl"),
        ("Czesc, jak sie masz?", "pl"),
        ("Môžeš mi prosím povedať, prečo to stále nefunguje?", "sk"),
        ("Mozes mi prosim povedat, preco to stale nefunguje?", "sk"),
        ("Som doma a teraz potrebujem pomoc s tym pocitacom.", "sk"),
        ("Dnes idem domov.", "sk"),
        ("Ľúbim ťa a chcem ísť domov.", "sk"),
        ("The build is working now and I can explain how this works. Díky.", "en"),
    ],
)
def test_detects_confident_current_language_with_or_without_accents(
    text: str, expected: str
) -> None:
    from bot.utils.degeneral_language import detect_degeneral_language

    assert detect_degeneral_language(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "1234?!",
        "lol",
        "no",
        "ok",
        "ahoj",
        "Čau, dáš mi to?",
        "Vezmi si to.",
        "áéíóúýčďňšťž",
        "Bonjour, comment ça va ? Je voudrais une réponse en français.",
        "Salut, je ne sais pas si tu peux me répondre.",
        "https://jsem.example.com/proc/muzes @english @preco <@1234567> <#456789>",
        "```python\nthis is why the code will not work\n```",
        "`Muzes mi prosim rict proc to nejde`",
        "``This is why the code does not work``",
    ],
)
def test_ambiguous_unknown_and_non_conversation_text_has_no_confident_language(text: str) -> None:
    from bot.utils.degeneral_language import detect_degeneral_language

    assert detect_degeneral_language(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Odpověz prosím anglicky, mám problém s účtem.", "en"),
        ("Odpovedaj mi prosim cesky.", "cs"),
        ("Proszę odpowiedz po słowacku.", "sk"),
        ("Answer in Slovak, please. I need help with this issue.", "sk"),
        ("Please reply in Czech and explain this error.", "cs"),
        ("Piš prosím po polsku, potřebuji vysvětlení.", "pl"),
        ("English please!", "en"),
        ("Slovak, please!", "sk"),
        ("Odpovedz po polsky.", "pl"),
        ("Chci odpověď v angličtině.", "en"),
        ("Můžeš odpovědět slovensky?", "sk"),
        ("po polsku", "pl"),
        ("Switch to Polish.", "pl"),
    ],
)
def test_explicit_language_request_overrides_language_of_the_current_message(
    text: str, expected: str
) -> None:
    from bot.utils.degeneral_language import resolve_degeneral_language

    assert resolve_degeneral_language(text, prior_language="cs") == expected


@pytest.mark.parametrize("text", ["lol", "no", "ok", "Čau, dáš mi to?"])
def test_ambiguous_short_message_keeps_recent_slovak_conversation(text: str) -> None:
    from bot.utils.degeneral_language import resolve_degeneral_language

    assert (
        resolve_degeneral_language(
            text,
            conversation_context=("Jsem doma a ted pracuju.", "Som tu a potrebujem vysvetlenie."),
            prior_language="cs",
        )
        == "sk"
    )


def test_clear_current_english_overrides_old_czech_conversation() -> None:
    from bot.utils.degeneral_language import resolve_degeneral_language

    assert (
        resolve_degeneral_language(
            "I need help with this computer because it does not work.",
            conversation_context=("Muzes mi prosim rict, proc to nejde?",),
            prior_language="cs",
        )
        == "en"
    )


def test_ignored_code_urls_and_mentions_do_not_override_spoken_language_or_requests() -> None:
    from bot.utils.degeneral_language import resolve_degeneral_language

    assert (
        resolve_degeneral_language(
            "Som tu a potrebujem pomoc. @jsem @muzes "
            "https://example.com/answer-in-english "
            "```Please reply in Czech. This is a clear English sentence.``` "
            "`Answer in Polish`"
        )
        == "sk"
    )


def test_prior_and_default_are_normalized_without_cross_call_state() -> None:
    from bot.utils.degeneral_language import resolve_degeneral_language

    assert resolve_degeneral_language("lol", prior_language="PL-pl") == "pl"
    assert resolve_degeneral_language("lol", prior_language="cz") == "cs"
    assert resolve_degeneral_language("lol", default="SK") == "sk"
    assert resolve_degeneral_language("lol", default="fr") == "cs"
    assert resolve_degeneral_language("Bonjour, comment ça va ?") == "cs"
    assert resolve_degeneral_language("lol") == "cs"


def test_only_the_last_eight_bounded_history_messages_are_considered() -> None:
    from bot.utils.degeneral_language import resolve_degeneral_language

    assert (
        resolve_degeneral_language(
            "lol", conversation_context=("Som tu a potrebujem pomoc.", *("ok" for _ in range(8)))
        )
        == "cs"
    )
    assert (
        resolve_degeneral_language(
            "lol", conversation_context=(" " * 1200 + "Som tu a potrebujem pomoc.",)
        )
        == "cs"
    )


def test_input_after_the_message_limit_cannot_force_a_language_switch() -> None:
    from bot.utils.degeneral_language import detect_degeneral_language, resolve_degeneral_language

    text = " " * 8000 + "Answer in English. I need help with this computer."
    assert detect_degeneral_language(text) is None
    assert resolve_degeneral_language(text, prior_language="sk") == "sk"
