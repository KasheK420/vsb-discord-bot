from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from bot.utils.price_watch import (
    DEFAULT_KOFOLA_RULE,
    DEFAULT_MONSTER_RULE,
    HistoryPoint,
    Offer,
    Rule,
    campaign_key,
    comparison_key,
    offer_key,
    qualify_offer,
    unit_price,
)

TODAY = date(2026, 10, 29)


def offer(**changes):
    base = Offer(
        product_key="energeticky-napoj-monster-energy",
        shop="Tesco",
        price_czk=D("27"),
        volume_l=D("0.5"),
        pack_count=1,
        valid_from=TODAY - timedelta(days=30),
        valid_to=TODAY + timedelta(days=5),
        club_condition="not_required",
        conditions="plech",
        source_url="https://www.kupi.cz/sleva/energeticky-napoj-monster-energy",
        locality="9413950",
        original_price_czk=None,
        reported_discount_pct=None,
        title="Energetický nápoj Monster Energy",
        variant="assorted:ruzné druhy, plech",
    )
    return replace(base, **changes)


@pytest.mark.parametrize("price,expected", [("27", True), ("27.01", False)])
def test_monster_price_boundary(price, expected):
    assert (
        bool(qualify_offer(offer(price_czk=D(price)), DEFAULT_MONSTER_RULE, [], TODAY)) is expected
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"volume_l": D("0.25")},
        {"volume_l": None},
        {"pack_count": 2},
        {"valid_from": TODAY + timedelta(days=1)},
        {"valid_to": TODAY - timedelta(days=1)},
        {"club_condition": "unknown"},
        {"variant": None},
        {"price_czk": D("0")},
    ],
)
def test_incomparable_or_invalid_offer_cannot_alert(changes):
    assert qualify_offer(offer(**changes), DEFAULT_MONSTER_RULE, [], TODAY) == []


@pytest.mark.parametrize("price,pack", [("21.90", 1), ("89.90", 4)])
def test_kofola_bottle_and_multipack_use_all_litres(price, pack):
    current = offer(product_key="kofola", price_czk=D(price), volume_l=D("2"), pack_count=pack)
    assert unit_price(current, "litr") == D(price) / (D(2) * pack)
    assert qualify_offer(current, DEFAULT_KOFOLA_RULE, [], TODAY)[0].kind == "price"


def test_source_discount_is_or_above_limit_and_requires_actual_reference():
    current = offer(price_czk=D("35"), original_price_czk=D("50"), reference_source="kupi")
    reasons = qualify_offer(current, DEFAULT_MONSTER_RULE, [], TODAY)
    assert [r.kind for r in reasons] == ["kupi"]
    assert reasons[0].discount_pct == D("30")
    assert reasons[0].reference_price == D("50")
    for changes in (
        {"original_price_czk": D("36")},
        {"original_price_czk": None},
        {"original_price_czk": D("0")},
        {"reference_source": None},
    ):
        assert (
            qualify_offer(
                replace(current, reported_discount_pct=D("90"), **changes),
                DEFAULT_MONSTER_RULE,
                [],
                TODAY,
            )
            == []
        )


def history(current, days=7, price="50"):
    return [
        HistoryPoint(replace(current, price_czk=D(price)), TODAY - timedelta(days=n + 1))
        for n in range(days)
    ]


def test_history_exact_20_percent_requires_seven_distinct_prior_days():
    current = offer(price_czk=D("40"))
    assert qualify_offer(current, DEFAULT_MONSTER_RULE, history(current), TODAY)[
        0
    ].discount_pct == D("20")
    assert qualify_offer(current, DEFAULT_MONSTER_RULE, history(current, 6), TODAY) == []
    repeated = [HistoryPoint(replace(current, price_czk=D("50")), TODAY - timedelta(days=1))] * 7
    assert qualify_offer(current, DEFAULT_MONSTER_RULE, repeated, TODAY) == []


def test_history_uses_daily_minima_median_and_excludes_today_stale_and_old():
    current = offer(price_czk=D("40"), valid_from=TODAY - timedelta(days=60))
    samples = history(current)
    samples += [HistoryPoint(replace(current, price_czk=D("1000")), TODAY - timedelta(days=1))]
    assert qualify_offer(current, DEFAULT_MONSTER_RULE, samples, TODAY)[0].reference_price == D(
        "50"
    )
    for bad in (
        HistoryPoint(current, TODAY),
        HistoryPoint(current, TODAY - timedelta(days=31)),
        HistoryPoint(current, TODAY - timedelta(days=7), fresh=False),
        HistoryPoint(
            replace(current, valid_from=TODAY + timedelta(days=1)), TODAY - timedelta(days=7)
        ),
    ):
        assert qualify_offer(current, DEFAULT_MONSTER_RULE, [*samples[:6], bad], TODAY) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"shop": "Albert"},
        {"variant": "original"},
        {"pack_count": 2},
        {"volume_l": D("1")},
        {"locality": "123456"},
        {"club_condition": "required"},
        {"conditions": "jen s kuponem"},
    ],
)
def test_history_never_crosses_comparison_identity(changes):
    current = offer(price_czk=D("40"))
    samples = [
        *history(current, 6),
        HistoryPoint(replace(current, price_czk=D("50"), **changes), TODAY - timedelta(days=7)),
    ]
    assert qualify_offer(current, DEFAULT_MONSTER_RULE, samples, TODAY) == []


def test_reference_selection_and_unrounded_percentage():
    current = offer(price_czk=D("35.001"), original_price_czk=D("50"), reference_source="kupi")
    assert qualify_offer(current, Rule(drop_percent=D("30"), reference="kupi"), [], TODAY) == []
    current = replace(current, price_czk=D("35"))
    assert qualify_offer(current, Rule(drop_percent=D("30"), reference="historie"), [], TODAY) == []
    assert (
        qualify_offer(current, Rule(drop_percent=D("30"), reference="kupi"), [], TODAY)[0].kind
        == "kupi"
    )


def test_identity_price_and_campaign_are_distinct_and_stable_for_inferred_start():
    current = offer(valid_from_inferred=True)
    next_day = replace(current, valid_from=TODAY)
    assert campaign_key(current) == campaign_key(next_day)
    assert comparison_key(current) == comparison_key(replace(current, valid_to=TODAY))
    assert offer_key(current) != offer_key(replace(current, price_czk=D("26")))
    assert campaign_key(current) != campaign_key(replace(current, valid_to=TODAY))


def test_previous_sample_must_have_been_valid_when_observed():
    current = offer(price_czk=D("40"), valid_from=TODAY)
    samples = history(current)
    # Backfilling today's active snapshot into preceding days is not history.
    assert qualify_offer(current, DEFAULT_MONSTER_RULE, samples, TODAY) == []
