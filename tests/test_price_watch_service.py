from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bot.services.price_watch_service import (
    can_add_custom,
    decode_offer,
    encode,
    notification_text,
    parse_rule,
)
from bot.utils.price_watch import Offer


def test_vip_gate_does_not_grant_access_for_unconfigured_role_zero():
    config = SimpleNamespace(vip_role_id=0, admin_role_id=100, developer_role_id=101)
    member = SimpleNamespace(
        roles=[SimpleNamespace(id=0)],
        guild_permissions=SimpleNamespace(administrator=False, manage_guild=False),
    )
    assert not can_add_custom(member, config, [])
    member.roles = [SimpleNamespace(id=20)]
    assert can_add_custom(member, config, [20])


def test_rule_rejects_nan_missing_rules_and_unknown_reference():
    for raw in ({}, {"price_limit": "NaN"}, {"drop_percent": "30", "reference": "unknown"}):
        with pytest.raises(ValueError):
            parse_rule(raw)
    rule = parse_rule({"drop_percent": "30", "reference": "historie"})
    assert rule.drop_percent == Decimal("30")


def test_snapshot_roundtrip_preserves_dates_decimals_and_conditions():
    offer = Offer(
        "monster",
        "Tesco",
        Decimal("26.90"),
        Decimal(".5"),
        1,
        date(2026, 10, 29),
        date(2026, 11, 3),
        "required",
        "různé druhy",
        "https://www.kupi.cz/sleva/monster",
        "9413950",
        title="Monster",
        variant="assorted",
    )
    restored = decode_offer(encode(offer))
    assert restored == offer
    text = notification_text(
        SimpleNamespace(offer=offer, product={"title": "Monster"}, reasons=[], unit="baleni")
    )
    assert "26,90" in text and "člen" in text and "0,5" in text


def test_preview_marks_unknown_conditions_and_locality_and_inferred_start():
    offer = Offer(
        "monster",
        "Tesco",
        Decimal("35"),
        Decimal(".5"),
        1,
        date(2026, 10, 29),
        date(2026, 11, 3),
        "unknown",
        "",
        "https://www.kupi.cz/sleva/monster",
        "9413950",
        variant="assorted",
        valid_from_inferred=True,
    )
    text = notification_text(
        SimpleNamespace(offer=offer, product={"title": "Monster"}, reasons=[], unit="baleni")
    )
    assert "Ostrava" in text and "neověřené" in text and "do 03." in text
    assert "29. 10." not in text


@pytest.mark.parametrize(
    "patch",
    [
        {"interval_hours": 1.9},
        {"interval_hours": True},
        {"channel_id": True},
        {"allowed_role_ids": [True]},
    ],
)
def test_settings_reject_boolean_ids_and_fractional_intervals(patch):
    from bot.services.price_watch_service import PriceWatchService

    with pytest.raises(ValueError):
        PriceWatchService(None, 1, settings=lambda: patch).settings()
