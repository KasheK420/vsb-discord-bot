"""Pure price-word recognition and in-memory spam protection."""

import unicodedata

import pytest


def test_plain_brand_words_are_returned_in_first_appearance_order() -> None:
    from bot.utils.price_triggers import trigger_products

    assert trigger_products("Kofola, Monster a zase kofola.") == ("kofola", "monster")


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("MONSTER!", ("monster",)),
        ("monstera", ("monster",)),
        ("monsteru", ("monster",)),
        ("monsterem", ("monster",)),
        ("monstery", ("monster",)),
        ("monsterů", ("monster",)),
        ("monsterům", ("monster",)),
        ("kofolu", ("kofola",)),
        ("kofoly", ("kofola",)),
        ("kofole", ("kofola",)),
        ("kofolou", ("kofola",)),
        ("kofolo", ("kofola",)),
        ("Dám si kofolu a monsterem to zapiju.", ("kofola", "monster")),
        (unicodedata.normalize("NFD", "MONSTERŮ"), ("monster",)),
        ("(monster), kofola?", ("monster", "kofola")),
        ("", ()),
        ("monsteraaa kofolada monsters monsterkofola", ()),
        ("_monster monster_ user_monster @monster @kofola", ()),
        ("žmonster monsterž 2monster monster2 中monster monster中", ()),
        ("monster\u0301 monstera\u0301 kofola\u0301", ()),
    ],
)
def test_only_complete_brand_words_and_czech_inflections_match(
    content: str, expected: tuple[str, ...]
) -> None:
    from bot.utils.price_triggers import trigger_products

    assert trigger_products(content) == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("https://shop.example/monster?q=kofola", ()),
        ("<https://shop.example/kofola> monster", ("monster",)),
        ("www.monster.cz/kofola", ()),
        ("monster.cz kofola.example/monster", ()),
        ("ftp://example.test/monster kofola", ("kofola",)),
        ("`monster` kofola", ("kofola",)),
        ("``monster ` kofola``", ()),
        ("```text\nmonster a kofola\n```", ()),
        ("~~~text\nmonster a kofola\n~~~", ()),
        ("```monster a kofola", ()),
        ("`monster a kofola", ()),
        ("> monster\n  > kofola", ()),
        ("> monster\nkofola", ("kofola",)),
        (">>> monster\nkofola", ()),
        ("> `monster\nkofola", ("kofola",)),
        ("[nápoj](https://example.test/monster) kofola", ("kofola",)),
    ],
)
def test_pasted_urls_code_and_quoted_lines_are_ignored(
    content: str, expected: tuple[str, ...]
) -> None:
    from bot.utils.price_triggers import trigger_products

    assert trigger_products(content) == expected


def test_only_the_first_8000_characters_are_scanned_without_cutting_words() -> None:
    from bot.utils.price_triggers import trigger_products

    assert trigger_products(" " * 8000 + "monster kofola") == ()
    assert trigger_products(" " * 7993 + "monster") == ("monster",)
    assert trigger_products(" " * 7993 + "monster ") == ("monster",)
    assert trigger_products(" " * 7993 + "monstera") == ()


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_one_event_can_claim_both_products_before_another_event() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    cooldown = TriggerCooldown(clock=FakeClock())

    assert cooldown.claim(10, 1, iter(("kofola", "monster", "kofola"))) == ("kofola", "monster")
    assert cooldown.claim(10, 2, ("monster", "kofola")) == ()
    assert cooldown.claim(11, 1, ("monster",)) == ()


def test_channel_cooldown_is_per_product_and_expires_at_ten_minutes() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    clock = FakeClock()
    cooldown = TriggerCooldown(clock=clock)

    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)
    assert cooldown.claim(10, 2, ("kofola", "monster")) == ("kofola",)
    assert cooldown.claim(11, 3, ("monster",)) == ("monster",)
    clock.now = 599.99
    assert cooldown.claim(10, 4, ("monster",)) == ()
    clock.now = 600.0
    assert cooldown.claim(10, 4, ("monster",)) == ("monster",)


def test_user_cooldown_covers_products_and_channels_for_thirty_seconds() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    clock = FakeClock()
    cooldown = TriggerCooldown(clock=clock)

    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)
    clock.now = 29.99
    assert cooldown.claim(11, 1, ("kofola",)) == ()
    clock.now = 30.0
    assert cooldown.claim(11, 1, ("kofola",)) == ("kofola",)


def test_rejected_claims_do_not_extend_either_cooldown() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    clock = FakeClock()
    cooldown = TriggerCooldown(clock=clock)

    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)
    clock.now = 10.0
    assert cooldown.claim(10, 2, ("monster",)) == ()
    assert cooldown.claim(11, 2, ("monster",)) == ("monster",)
    clock.now = 20.0
    assert cooldown.claim(12, 1, ("kofola",)) == ()
    clock.now = 30.0
    assert cooldown.claim(12, 1, ("kofola",)) == ("kofola",)
    clock.now = 599.0
    assert cooldown.claim(10, 3, ("monster",)) == ()
    clock.now = 600.0
    assert cooldown.claim(10, 3, ("monster",)) == ("monster",)


def test_empty_claim_does_not_consume_user_cooldown() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    cooldown = TriggerCooldown(clock=FakeClock())

    assert cooldown.claim(10, 1, ()) == ()
    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)


def test_bounded_channel_store_evicts_oldest_even_after_a_denied_revisit() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    cooldown = TriggerCooldown(user_seconds=0, max_entries=2, clock=FakeClock())

    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)
    assert cooldown.claim(11, 1, ("monster",)) == ("monster",)
    assert cooldown.claim(10, 2, ("monster",)) == ()
    assert cooldown.claim(12, 1, ("monster",)) == ("monster",)
    assert cooldown.claim(11, 1, ("monster",)) == ()
    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)


def test_bounded_user_store_evicts_oldest_even_after_a_denied_revisit() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    cooldown = TriggerCooldown(channel_seconds=0, max_entries=2, clock=FakeClock())

    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)
    assert cooldown.claim(10, 2, ("monster",)) == ("monster",)
    assert cooldown.claim(10, 1, ("monster",)) == ()
    assert cooldown.claim(10, 3, ("monster",)) == ("monster",)
    assert cooldown.claim(10, 2, ("monster",)) == ()
    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)


def test_configured_durations_control_expiry() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    clock = FakeClock()
    cooldown = TriggerCooldown(channel_seconds=3, user_seconds=2, clock=clock)

    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)
    clock.now = 2.0
    assert cooldown.claim(11, 1, ("monster",)) == ("monster",)
    assert cooldown.claim(10, 2, ("monster",)) == ()
    clock.now = 3.0
    assert cooldown.claim(10, 2, ("monster",)) == ("monster",)


def test_rolling_user_limits_stop_one_person_spamming_across_products() -> None:
    from bot.utils.price_triggers import TriggerCooldown

    clock = FakeClock()
    cooldown = TriggerCooldown(
        channel_seconds=0, user_seconds=60, user_hourly_limit=2, user_daily_limit=3, clock=clock
    )

    assert cooldown.claim(10, 1, ("monster",)) == ("monster",)
    clock.now = 60.0
    assert cooldown.claim(11, 1, ("kofola",)) == ("kofola",)
    clock.now = 600.0
    assert cooldown.claim(12, 1, ("monster",)) == ()  # hourly cap
    assert cooldown.claim(12, 2, ("monster",)) == ("monster",)  # others unaffected
    clock.now = 3601.0
    assert cooldown.claim(12, 1, ("monster",)) == ("monster",)
    clock.now = 7300.0
    assert cooldown.claim(12, 1, ("kofola",)) == ()  # daily cap
    clock.now = 86401.0
    assert cooldown.claim(12, 1, ("kofola",)) == ("kofola",)


@pytest.mark.parametrize("limit", [0, -1])
def test_cooldown_requires_a_positive_storage_bound(limit: int) -> None:
    from bot.utils.price_triggers import TriggerCooldown

    with pytest.raises(ValueError, match="max_entries"):
        TriggerCooldown(max_entries=limit)
