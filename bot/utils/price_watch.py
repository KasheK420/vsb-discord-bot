"""Pure price rules. Decimal arithmetic and identities are shared by storage and delivery."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import TypeGuard


@dataclass(frozen=True)
class Offer:
    product_key: str
    shop: str
    price_czk: Decimal
    volume_l: Decimal | None
    pack_count: int
    valid_from: date
    valid_to: date
    club_condition: str
    conditions: str
    source_url: str
    locality: str
    original_price_czk: Decimal | None = None
    reported_discount_pct: Decimal | None = None
    title: str = ""
    variant: str | None = None
    reference_source: str | None = None
    # Active-until rows do not disclose the campaign start. Never let the
    # observation date turn an unchanged campaign into a new notification.
    valid_from_inferred: bool = False


@dataclass(frozen=True)
class Rule:
    price_limit: Decimal | None = None
    unit: str = "baleni"
    drop_percent: Decimal | None = None
    reference: str = "oboji"
    required_volume_l: Decimal | None = None
    kupi_drop_percent: Decimal | None = None
    history_drop_percent: Decimal | None = None

    def __post_init__(self) -> None:
        if self.unit not in {"baleni", "litr"} or self.reference not in {
            "kupi",
            "historie",
            "oboji",
        }:
            raise ValueError("Unknown price unit or reference")
        if self.price_limit is not None and (
            not self.price_limit.is_finite() or self.price_limit <= 0
        ):
            raise ValueError("Price limit must be positive")
        for percentage in (self.drop_percent, self.kupi_drop_percent, self.history_drop_percent):
            if percentage is not None and (not percentage.is_finite() or not 0 < percentage <= 100):
                raise ValueError("Percentage must be between 0 and 100")


@dataclass(frozen=True)
class QualificationReason:
    kind: str
    current_price: Decimal
    reference_price: Decimal | None
    discount_pct: Decimal | None
    text: str


@dataclass(frozen=True)
class HistoryPoint:
    offer: Offer
    observed_on: date
    observed_at: datetime | None = None
    fresh: bool = True


DEFAULT_MONSTER_RULE = Rule(
    price_limit=Decimal("27"),
    required_volume_l=Decimal("0.5"),
    kupi_drop_percent=Decimal("30"),
    history_drop_percent=Decimal("20"),
)
DEFAULT_KOFOLA_RULE = Rule(
    price_limit=Decimal("12"),
    unit="litr",
    kupi_drop_percent=Decimal("30"),
    history_drop_percent=Decimal("20"),
)


def _positive(value: Decimal | None) -> TypeGuard[Decimal]:
    return value is not None and value.is_finite() and value > 0


def unit_price(offer: Offer, unit: str = "baleni") -> Decimal | None:
    if not _positive(offer.price_czk) or offer.pack_count < 1:
        return None
    if unit == "baleni":
        return offer.price_czk
    if unit != "litr":
        raise ValueError("Unknown price unit")
    if not _positive(offer.volume_l):
        return None
    return offer.price_czk / (offer.volume_l * offer.pack_count)


def _identity(offer: Offer) -> tuple:
    return (
        offer.product_key,
        offer.variant,
        offer.shop.casefold().strip(),
        str(offer.volume_l.normalize()) if offer.volume_l is not None else None,
        offer.pack_count,
        offer.locality,
        offer.club_condition,
        offer.conditions.strip(),
    )


def _key(parts: tuple) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, default=str).encode()).hexdigest()


def comparison_key(offer: Offer) -> str:
    """Same product/variant, pack, shop, locality and actual purchase conditions."""
    return _key(_identity(offer))


def campaign_key(offer: Offer) -> str:
    return _key(
        (*_identity(offer), None if offer.valid_from_inferred else offer.valid_from, offer.valid_to)
    )


def offer_key(offer: Offer) -> str:
    return _key((campaign_key(offer), str(offer.price_czk.normalize())))


def _valid(offer: Offer, today: date) -> bool:
    return (
        bool(offer.product_key and offer.shop and offer.variant and offer.locality)
        and offer.club_condition in {"required", "not_required"}
        and _positive(offer.price_czk)
        and _positive(offer.volume_l)
        and isinstance(offer.pack_count, int)
        and 1 <= offer.pack_count <= 100
        and offer.valid_from <= today <= offer.valid_to
    )


def history_reference(
    offer: Offer, history: list[HistoryPoint], today: date, unit: str = "baleni"
) -> Decimal | None:
    daily: dict[date, Decimal] = {}
    for point in history:
        if not point.fresh or not today - timedelta(days=30) <= point.observed_on < today:
            continue
        if not _valid(point.offer, point.observed_on) or comparison_key(
            point.offer
        ) != comparison_key(offer):
            continue
        if point.observed_at is not None:
            from zoneinfo import ZoneInfo

            if (
                point.observed_at.tzinfo is None
                or point.observed_at.astimezone(ZoneInfo("Europe/Prague")).date()
                != point.observed_on
            ):
                continue
        price = unit_price(point.offer, unit)
        if price is not None:
            daily[point.observed_on] = min(daily.get(point.observed_on, price), price)
    return median(daily.values()) if len(daily) >= 7 else None


def qualify_offer(
    offer: Offer, rule: Rule, history: list[HistoryPoint], today: date
) -> list[QualificationReason]:
    """All active rules are OR alternatives; unknown comparison facts fail closed."""
    if not _valid(offer, today):
        return []
    if rule.required_volume_l is not None and (
        offer.volume_l != rule.required_volume_l or offer.pack_count != 1
    ):
        return []
    current = unit_price(offer, rule.unit)
    if current is None:
        return []
    reasons: list[QualificationReason] = []
    if rule.price_limit is not None and current <= rule.price_limit:
        reasons.append(
            QualificationReason(
                "price",
                current,
                rule.price_limit,
                None,
                f"Cena {current:g} Kč je do limitu {rule.price_limit:g} Kč",
            )
        )
    source_threshold = (
        rule.kupi_drop_percent if rule.kupi_drop_percent is not None else rule.drop_percent
    )
    history_threshold = (
        rule.history_drop_percent if rule.history_drop_percent is not None else rule.drop_percent
    )
    if (
        rule.reference in {"kupi", "oboji"}
        and source_threshold is not None
        and _positive(offer.original_price_czk)
        and offer.reference_source == "kupi"
    ):
        discount = (offer.original_price_czk - offer.price_czk) / offer.original_price_czk * 100
        if discount >= source_threshold:
            reasons.append(
                QualificationReason(
                    "kupi",
                    offer.price_czk,
                    offer.original_price_czk,
                    discount,
                    f"-{discount:.1f} % podle Kupi, {offer.original_price_czk:g} → {offer.price_czk:g} Kč",
                )
            )
    if rule.reference in {"historie", "oboji"} and history_threshold is not None:
        reference = history_reference(offer, history, today, rule.unit)
        if _positive(reference):
            discount = (reference - current) / reference * 100
            if discount >= history_threshold:
                reasons.append(
                    QualificationReason(
                        "historie",
                        current,
                        reference,
                        discount,
                        f"-{discount:.1f} % proti našemu 30dennímu mediánu pozorovaných nabídek",
                    )
                )
    return reasons
