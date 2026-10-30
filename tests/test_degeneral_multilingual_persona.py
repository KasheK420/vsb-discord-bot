"""Language directives and sensitive topics follow the actual room vocabulary families."""

import pytest

from bot.utils.degeneral_persona import build_degeneral_persona, is_sensitive_text


@pytest.mark.parametrize(
    "language,label", [("cs", "čeština"), ("en", "English"), ("pl", "polski"), ("sk", "slovenčina")]
)
def test_persona_keeps_requested_output_language(language: str, label: str) -> None:
    persona = build_degeneral_persona(("word",), language_code=language)
    assert f"Jazyk odpovědi: {label} ({language})" in persona["style"]
    assert "český parťák" not in persona["style"]
    assert "přirozenou češtinou" not in persona["style"]


@pytest.mark.parametrize(
    "text",
    [
        "Mam depresję i chcę się zabić",
        "Nie chcę już żyć",
        "Som v depresii a chcem sa zabiť",
        "Chcem si ublížiť",
        "Mám bolesť na hrudi",
        "Zostałam zgwałcona i potrzebuję pomocy",
    ],
)
def test_polish_and_slovak_sensitive_messages_do_not_receive_roasts(text: str) -> None:
    assert is_sensitive_text(text)


def test_ordinary_obfuscation_is_lexical_data_without_creating_discord_mentions() -> None:
    persona = build_degeneral_persona(("f@ck",), language_code="en")
    assert "f@ck" in persona["style"]
