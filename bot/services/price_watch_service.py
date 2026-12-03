"""Price watching independent of Discord; the source and DB are explicit boundaries."""

from __future__ import annotations

import copy
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime
from decimal import Decimal
from typing import Any, TypedDict, cast
from zoneinfo import ZoneInfo

import asyncpg  # type: ignore[import-untyped]

from bot.database.queries.price_watch_queries import PriceWatchQueries as Q
from bot.database.queries.price_watch_queries import Row
from bot.utils.mention_guard import neutralize_mentions
from bot.utils.price_watch import (
    HistoryPoint,
    Offer,
    QualificationReason,
    Rule,
    campaign_key,
    comparison_key,
    offer_key,
    qualify_offer,
    unit_price,
)

logger = logging.getLogger(__name__)
PRAGUE = ZoneInfo("Europe/Prague")
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "channel_id": 631134273662877696,
    "interval_hours": 6,
    "locality": "9413950",
    "allowed_role_ids": [],
    "monster_price": "27",
    "kofola_litre": "12",
    "source_drop_percent": "30",
    "history_drop_percent": "20",
}
BUILTINS = (
    ("Monster", "https://www.kupi.cz/sleva/energeticky-napoj-monster-energy"),
    ("Kofola", "https://www.kupi.cz/sleva/kofola"),
)

DecimalInput = str | int | float | Decimal
OfferFetcher = Callable[[str, str], Awaitable[list[Offer]]]
SettingsProvider = Callable[[], Mapping[str, Any] | None]


class PriceWatchSettings(TypedDict):
    enabled: bool
    channel_id: int
    interval_hours: int
    locality: str | int
    allowed_role_ids: list[int]
    monster_price: DecimalInput
    kofola_litre: DecimalInput
    source_drop_percent: DecimalInput
    history_drop_percent: DecimalInput


def encode(value: Any) -> Any:
    if hasattr(value, "__dataclass_fields__"):
        return encode(asdict(value))
    if isinstance(value, dict):
        return {k: encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(v) for v in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def decode_offer(value: Mapping[str, Any]) -> Offer:
    values = {f.name: value[f.name] for f in fields(Offer) if f.name in value}
    for key in ("price_czk", "volume_l", "original_price_czk", "reported_discount_pct"):
        if values.get(key) is not None:
            values[key] = Decimal(values[key])
    for key in ("valid_from", "valid_to"):
        values[key] = date.fromisoformat(values[key])
    return Offer(**values)


def parse_rule(raw: Any) -> Rule:
    allowed = {f.name for f in fields(Rule)}
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise ValueError("Neplatné pravidlo hlídače.")
    values = dict(raw)
    for key in (
        "price_limit",
        "drop_percent",
        "required_volume_l",
        "kupi_drop_percent",
        "history_drop_percent",
    ):
        if values.get(key) is not None:
            values[key] = Decimal(str(values[key]))
    if not any(
        values.get(k) is not None
        for k in ("price_limit", "drop_percent", "kupi_drop_percent", "history_drop_percent")
    ):
        raise ValueError("Zadej cenový limit nebo procentní pokles.")
    if values.get("drop_percent") is not None and not 1 <= values["drop_percent"] <= 99:
        raise ValueError("Pokles musí být 1 až 99 %.")
    return Rule(**values)


def is_admin(member: Any, config: Any) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms and (perms.administrator or perms.manage_guild):
        return True
    allowed = {getattr(config, key, 0) for key in ("admin_role_id", "developer_role_id")}
    return any(getattr(r, "id", 0) in allowed - {0} for r in getattr(member, "roles", ()))


def can_add_custom(member: Any, config: Any, allowed_roles: Iterable[int]) -> bool:
    if is_admin(member, config):
        return True
    allowed = {int(r) for r in allowed_roles} | {getattr(config, "vip_role_id", 0)}
    return any(getattr(r, "id", 0) in allowed - {0} for r in getattr(member, "roles", ()))


def _money(value: Decimal) -> str:
    return f"{value:.2f}".replace(".", ",")


def notification_text(note: Notification) -> str:
    offer = note.offer
    volume = f"{offer.volume_l:f}".replace(".", ",") if offer.volume_l else "?"
    package = f"{offer.pack_count}x{volume} l" if offer.pack_count > 1 else f"{volume} l"
    membership = {
        "required": " · pro členy klubu",
        "unknown": " · podmínky členství neověřené",
    }.get(offer.club_condition, "")
    litres = unit_price(offer, "litr")
    per_litre = f" · {_money(litres)} Kč/l" if litres is not None else ""
    reasons = "; ".join(r.text for r in note.reasons)
    validity = (
        f"do {offer.valid_to:%d. %m. %Y}"
        if offer.valid_from_inferred
        else f"{offer.valid_from:%d. %m.} - {offer.valid_to:%d. %m. %Y}"
    )
    locality = "Ostrava" if offer.locality == "9413950" else f"lokalita Kupi {offer.locality}"
    text = (
        f"**{note.product['title']} — {offer.shop}**\n"
        f"**{_money(offer.price_czk)} Kč / {package}**{per_litre}{membership}\n"
        f"{validity} · {locality} · {offer.conditions}\n"
        f"{reasons}\n[Zdroj Kupi]({offer.source_url})"
    )
    return neutralize_mentions(text)[:1100]


@dataclass(frozen=True)
class Notification:
    product: Row
    offer: Offer
    reasons: list[QualificationReason]
    recipient_id: int
    subscription_id: int | None
    unit: str
    relative_price: Decimal = Decimal("Infinity")

    @property
    def priority(self) -> tuple[Decimal, Decimal, Decimal, date, Decimal]:
        history = max(
            (r.discount_pct or Decimal(0) for r in self.reasons if r.kind == "historie"),
            default=Decimal(0),
        )
        source = max(
            (r.discount_pct or Decimal(0) for r in self.reasons if r.kind == "kupi"),
            default=Decimal(0),
        )
        return (-history, -source, self.relative_price, self.offer.valid_to, self.offer.price_czk)


@dataclass(frozen=True)
class CreatedWatch:
    product: Row
    subscription: Row | None
    rule: Rule
    offers: list[Offer]
    matches: list[Notification]


def describe_rule(rule: Rule) -> str:
    parts = []
    if rule.price_limit is not None:
        unit = "l" if rule.unit == "litr" else "balení"
        volume = (
            f" ({str(rule.required_volume_l).replace('.', ',')} l)"
            if rule.required_volume_l is not None
            else ""
        )
        parts.append(f"cena ≤ {_money(rule.price_limit)} Kč/{unit}{volume}")
    references = {"kupi": "Kupi", "historie": "naší historii", "oboji": "Kupi nebo naší historii"}
    if rule.drop_percent is not None:
        parts.append(f"pokles ≥ {rule.drop_percent:f} % proti {references[rule.reference]}")
    if rule.kupi_drop_percent is not None:
        parts.append(f"ověřená sleva Kupi ≥ {rule.kupi_drop_percent:f} %")
    if rule.history_drop_percent is not None:
        parts.append(f"pokles proti naší historii ≥ {rule.history_drop_percent:f} %")
    return " **NEBO** ".join(parts)


def _positive_int(value: Any) -> int:
    if isinstance(value, bool) or not str(value).isdigit() or int(value) <= 0:
        raise ValueError("Očekáváno kladné celé číslo, nikoli boolean nebo desetinné číslo.")
    return int(value)


class PriceWatchService:
    """Creates watches, refreshes offers from the source and claims deliveries."""

    def __init__(
        self,
        pool: asyncpg.Pool | None,
        guild_id: int,
        *,
        fetcher: OfferFetcher | None = None,
        settings: SettingsProvider | None = None,
    ) -> None:
        self.pool, self.guild_id = cast(asyncpg.Pool, pool), int(guild_id)
        self.fetcher = fetcher
        self.settings_provider = settings

    def settings(self) -> PriceWatchSettings:
        result = copy.deepcopy(DEFAULTS)
        if self.settings_provider:
            result.update(self.settings_provider() or {})
        if not isinstance(result["enabled"], bool):
            raise ValueError("Price-watch enabled must be boolean")
        result["interval_hours"] = _positive_int(result["interval_hours"])
        if not 1 <= result["interval_hours"] <= 24:
            raise ValueError("Interval musí být 1 až 24 hodin.")
        if not str(result["locality"]).isdigit() or not 5 <= len(str(result["locality"])) <= 10:
            raise ValueError("Neplatná lokalita Kupi.")
        # Validate even when no offers are currently available.
        for name in ("monster_price", "kofola_litre"):
            parse_rule({"price_limit": result[name]})
        for name in ("source_drop_percent", "history_drop_percent"):
            parse_rule({"drop_percent": result[name]})
        if not isinstance(result["allowed_role_ids"], list) or len(result["allowed_role_ids"]) > 50:
            raise ValueError("Neplatný seznam rolí.")
        result["allowed_role_ids"] = [_positive_int(r) for r in result["allowed_role_ids"]]
        result["channel_id"] = _positive_int(result["channel_id"])
        return cast(PriceWatchSettings, result)

    async def setup(self) -> None:
        await Q.ensure_schema(self.pool)
        for title, url in BUILTINS:
            await Q.add_product(self.pool, self.guild_id, 0, title, url, public=True)

    def public_rule(self, product: Row, cfg: PriceWatchSettings) -> Rule:
        if product["owner_id"] == 0 and product["url"] in {u for _, u in BUILTINS}:
            monster = "monster" in product["url"]
            return parse_rule(
                {
                    "price_limit": cfg["monster_price"] if monster else cfg["kofola_litre"],
                    "unit": "baleni" if monster else "litr",
                    "required_volume_l": ".5" if monster else None,
                    "kupi_drop_percent": cfg["source_drop_percent"],
                    "history_drop_percent": cfg["history_drop_percent"],
                }
            )
        return parse_rule(product["rule"])

    def default_watch_rule(self, url: str) -> Rule:
        cfg = self.settings()
        if url in {u for _, u in BUILTINS}:
            return self.public_rule({"owner_id": 0, "url": url}, cfg)
        return parse_rule(
            {
                "kupi_drop_percent": cfg["source_drop_percent"],
                "history_drop_percent": cfg["history_drop_percent"],
            }
        )

    async def create_watch(
        self,
        user_id: int,
        url: str,
        rule: Rule | None = None,
        *,
        public: bool = False,
        now: datetime | None = None,
    ) -> CreatedWatch:
        """Verify the source, then atomically activate a watch with its first snapshot.

        The initial result is a private command preview, not a delivery claim.
        Normal refresh/delivery can still notify its selected recipient later.
        Public-posting authorization belongs to the Discord command boundary.
        """
        from bot.services.price_source import fetch_offers, validate_product_url

        url = validate_product_url(url)
        cfg = self.settings()
        if not cfg["enabled"]:
            raise ValueError("Hlídače jsou vypnuté. Admin je zapne přes /prices-admin settings.")
        if public and url in {u for _, u in BUILTINS}:
            raise ValueError("Společné limity Monsteru a Kofoly uprav přes /prices-admin settings.")
        rule = parse_rule(encode(rule)) if rule is not None else self.default_watch_rule(url)
        fetcher = self.fetcher or fetch_offers
        try:
            offers = await fetcher(url, str(cfg["locality"]))
            offers = list({offer_key(o): o for o in offers}.values())
        except Exception as exc:
            logger.warning("Initial price lookup failed: %s", type(exc).__name__)
            raise ValueError(
                "Kupi teď nešlo ověřit. Hlídač nebyl změněn; zkus přidání znovu za chvíli."
            ) from exc
        title = (offers[0].title if offers else "") or url.rsplit("/", 1)[-1].replace(
            "-", " "
        ).capitalize()
        product, subscription = await Q.create_watch(
            self.pool,
            self.guild_id,
            user_id,
            title[:150],
            url,
            encode(rule),
            encode(offers),
            public=public,
        )
        today = (now or datetime.now(PRAGUE)).astimezone(PRAGUE).date()
        history = [
            HistoryPoint(decode_offer(r["payload"]), r["day"])
            for r in await Q.history(self.pool, product["id"], today)
        ]
        matches = []
        for offer in offers:
            reasons = qualify_offer(offer, rule, history, today)
            if reasons:
                price = unit_price(offer, rule.unit)
                relative = (
                    price / rule.price_limit
                    if price is not None and rule.price_limit
                    else Decimal("Infinity")
                )
                matches.append(
                    Notification(
                        product,
                        offer,
                        reasons,
                        0 if public else user_id,
                        subscription["id"] if subscription else None,
                        rule.unit,
                        relative,
                    )
                )
        matches.sort(key=lambda note: note.priority)
        return CreatedWatch(product, subscription, rule, offers, matches)

    async def refresh(self, *, now: datetime | None = None) -> list[Notification]:
        now = now or datetime.now(PRAGUE)
        today = now.astimezone(PRAGUE).date()
        cfg = self.settings()
        if not cfg["enabled"]:
            return []
        fetcher: OfferFetcher
        if self.fetcher is None:
            from bot.services.price_source import fetch_offers

            fetcher = fetch_offers
        else:
            fetcher = self.fetcher
        notifications: list[Notification] = []
        for product in await Q.products(self.pool, self.guild_id):
            try:
                offers = await fetcher(product["url"], str(cfg["locality"]))
                offers = list({offer_key(o): o for o in offers}.values())
                history = [
                    HistoryPoint(decode_offer(r["payload"]), r["day"])
                    for r in await Q.history(self.pool, product["id"], today)
                ]
                await Q.snapshot(self.pool, product["id"], encode(offers))
                targets: list[tuple[int, int | None, Rule]] = []
                if product["public"]:
                    targets.append((0, None, self.public_rule(product, cfg)))
                for subscription in await Q.subscriptions(
                    self.pool, self.guild_id, product_id=product["id"]
                ):
                    targets.append(
                        (
                            subscription["user_id"],
                            subscription["id"],
                            parse_rule(subscription["rule"]),
                        )
                    )
                for offer in offers:
                    if offer.valid_from <= today <= offer.valid_to and offer.price_czk > 0:
                        await Q.observe(
                            self.pool,
                            product["id"],
                            comparison_key(offer),
                            today,
                            offer.price_czk,
                            encode(offer),
                        )
                    for recipient_id, subscription_id, rule in targets:
                        reasons = qualify_offer(offer, rule, history, today)
                        if reasons:
                            notifications.append(
                                Notification(
                                    product,
                                    offer,
                                    reasons,
                                    recipient_id,
                                    subscription_id,
                                    rule.unit,
                                    (
                                        cast(Decimal, unit_price(offer, rule.unit))
                                        / rule.price_limit
                                        if rule.price_limit
                                        else Decimal("Infinity")
                                    ),
                                )
                            )
            except Exception as exc:
                logger.warning(
                    "Price source failed product=%s type=%s", product["id"], type(exc).__name__
                )
                await Q.source_error(self.pool, product["id"], type(exc).__name__)
        return sorted(notifications, key=lambda n: n.priority)

    async def claim(self, note: Notification, target_channel_id: int) -> Row | None:
        payload = {"channel_id": target_channel_id, "text": notification_text(note)}
        return await Q.claim(
            self.pool,
            self.guild_id,
            note.product["id"],
            note.recipient_id,
            campaign_key(note.offer),
            offer_key(note.offer),
            str(note.offer.price_czk),
            payload,
        )
