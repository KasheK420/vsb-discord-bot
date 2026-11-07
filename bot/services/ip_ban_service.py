# bot/services/ip_ban_service.py
#
# Banlist for the public webserver, with an optional push to Cloudflare.
#
# Enforcement is deliberately two-layered:
#
#   1. Locally, an aiohttp middleware rejects the request before any handler
#      runs. Always works, needs no third party, takes effect instantly.
#   2. At the edge, a Cloudflare IP Access Rule stops the traffic before it ever
#      reaches the server. Best effort — if the API call fails, layer 1 still
#      holds and the ban is simply not mirrored.
#
# The in-process cache is what the middleware actually consults, so a blocked
# request costs a set lookup rather than a database round trip.
#
# GEO blocking is NOT here. "Only European countries" is an allowlist, and IP
# Access Rules can only enumerate what to block; expressing it needs one WAF
# custom rule (`not ip.geoip.country in {...}`), and the token in use was
# verified on 2026-07-26 to lack Zone > Firewall Services permission. Once the
# token is upgraded the rule belongs alongside this service.
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp

from bot.database.database_service import database_service
from bot.database.queries.ip_ban_queries import IPBanQueries

logger = logging.getLogger(__name__)

CF_API_BASE = "https://api.cloudflare.com/client/v4"

# How often lapsed bans are swept out of the table and the cache.
PURGE_INTERVAL_SECONDS = 15 * 60


# --------------------------------------------------------------------------- #
# Pure helpers (tested in tests/test_ip_ban.py)
# --------------------------------------------------------------------------- #


def normalize_ip(value: str | None) -> str | None:
    """
    Validate and canonicalise an IP or CIDR, or return None.

    Canonicalising matters: ``2001:DB8::1`` and ``2001:db8:0:0:0:0:0:1`` are the
    same host, and a banlist keyed on raw strings would let the second form walk
    straight through a ban on the first.
    """
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if "/" in text:
            return str(ipaddress.ip_network(text, strict=False))
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def is_bannable(value: str | None) -> bool:
    """
    False for anything we must never ban: private, loopback, link-local and
    reserved space.

    Without this, one misconfigured reverse proxy — which makes every request
    appear to come from a docker-internal address — would ban the proxy itself
    and take the whole site down.
    """
    ip = normalize_ip(value)
    if ip is None:
        return False
    try:
        obj = ipaddress.ip_network(ip, strict=False) if "/" in ip else ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not (
        obj.is_private
        or obj.is_loopback
        or obj.is_link_local
        or obj.is_multicast
        or obj.is_reserved
        or obj.is_unspecified
    )


def parse_duration(text: str | None) -> timedelta | None:
    """
    Parse ``30m`` / ``12h`` / ``7d`` / ``perm`` into a timedelta.

    None means permanent — both for an explicit "perm" and for unparseable
    input, so a typo produces a ban that a human notices rather than one that
    silently expires.
    """
    if not text:
        return None
    t = text.strip().lower()
    if t in ("perm", "permanent", "forever", "trvale", "navzdy"):
        return None
    units = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
    if len(t) < 2 or t[-1] not in units:
        return None
    try:
        amount = int(t[:-1])
    except ValueError:
        return None
    if amount <= 0:
        return None
    return timedelta(seconds=amount * units[t[-1]])


def format_ban_line(row: dict[str, Any]) -> str:
    """One banlist row rendered for a Discord embed."""
    expires = row.get("expires_at")
    when = "trvale" if expires is None else f"do <t:{int(expires.timestamp())}:R>"
    edge = "☁️" if row.get("cf_rule_id") else "🖥️"
    reason = (row.get("reason") or "").strip() or "bez důvodu"
    blocked = row.get("hits_blocked") or 0
    return f"{edge} `{row['ip']}` — {reason} ({when}, zablokováno {blocked}x)"


# --------------------------------------------------------------------------- #
# Cloudflare client
# --------------------------------------------------------------------------- #


class CloudflareClient:
    """
    Thin wrapper over Cloudflare's IP Access Rules.

    Every method returns None on failure instead of raising: an edge push is an
    optimisation, and a Cloudflare outage must never stop the local ban from
    being recorded.
    """

    def __init__(self, token: str | None = None, zone_id: str | None = None):
        self.token = token or os.getenv("CF_API_TOKEN")
        self.zone_id = zone_id or os.getenv("CF_ZONE_ID")

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.zone_id)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    async def block_ip(self, ip: str, note: str) -> str | None:
        """Create a block rule. Returns the rule id, or None."""
        if not self.enabled:
            return None
        target = "ip_range" if "/" in ip else "ip"
        body = {
            "mode": "block",
            "configuration": {"target": target, "value": ip},
            "notes": note[:1000],
        }
        try:
            async with (
                aiohttp.ClientSession() as s,
                s.post(
                    f"{CF_API_BASE}/zones/{self.zone_id}/firewall/access_rules/rules",
                    headers=self._headers(),
                    json=body,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as r,
            ):
                data = await r.json()
                if not data.get("success"):
                    logger.warning("[IPBan] Cloudflare refused %s: %s", ip, data.get("errors"))
                    return None
                return (data.get("result") or {}).get("id")
        except Exception as e:
            logger.warning("[IPBan] Cloudflare block failed for %s: %s", ip, e)
            return None

    async def unblock(self, rule_id: str) -> bool:
        if not self.enabled or not rule_id:
            return False
        try:
            async with (
                aiohttp.ClientSession() as s,
                s.delete(
                    f"{CF_API_BASE}/zones/{self.zone_id}/firewall/access_rules/rules/{rule_id}",
                    headers=self._headers(),
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as r,
            ):
                return (await r.json()).get("success", False)
        except Exception as e:
            logger.warning("[IPBan] Cloudflare unblock failed for %s: %s", rule_id, e)
            return False

    async def verify(self) -> tuple[bool, str]:
        """Check the token can actually read the zone's rules (used by /ipban status)."""
        if not self.enabled:
            return False, "CF_API_TOKEN nebo CF_ZONE_ID není nastaveno"
        try:
            async with (
                aiohttp.ClientSession() as s,
                s.get(
                    f"{CF_API_BASE}/zones/{self.zone_id}/firewall/access_rules/rules",
                    headers=self._headers(),
                    params={"per_page": "1"},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as r,
            ):
                data = await r.json()
                if data.get("success"):
                    total = (data.get("result_info") or {}).get("total_count", "?")
                    return True, f"OK ({total} pravidel v zóně)"
                return False, str(data.get("errors"))
        except Exception as e:
            return False, str(e)


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #


class IPBanService:
    def __init__(self, embed_logger=None):
        self.embed_logger = embed_logger
        self.cloudflare = CloudflareClient()
        # Consulted by the middleware on every request — a DB round trip per
        # request would make the ban more expensive than the abuse.
        self._cache: set[str] = set()
        self._purge_task: asyncio.Task | None = None

    async def setup(self) -> None:
        await IPBanQueries.ensure_schema(database_service.pool)
        await self.reload_cache()
        if self._purge_task is None:
            self._purge_task = asyncio.create_task(self._purge_loop(), name="ipban-purge-loop")
        logger.info(
            "[IPBan] ready — %d aktivních banů, Cloudflare %s",
            len(self._cache),
            "zapnut" if self.cloudflare.enabled else "vypnut",
        )

    async def stop(self) -> None:
        if self._purge_task:
            self._purge_task.cancel()
            self._purge_task = None

    async def reload_cache(self) -> None:
        self._cache = set(await IPBanQueries.active_ips(database_service.pool))

    def is_banned(self, ip: str | None) -> bool:
        """Hot path — plain set membership, no I/O."""
        if not ip:
            return False
        return ip in self._cache

    @property
    def cached_count(self) -> int:
        """How many bans the middleware is currently enforcing."""
        return len(self._cache)

    async def ban(
        self,
        ip: str,
        *,
        reason: str,
        added_by: str = "auto",
        duration: timedelta | None = None,
        push_to_cloudflare: bool = True,
    ) -> tuple[bool, str]:
        """Add a ban. Returns (ok, human message)."""
        normalized = normalize_ip(ip)
        if normalized is None:
            return False, f"`{ip}` není platná IP adresa ani rozsah."
        if not is_bannable(normalized):
            # Refusing private space is what stops a proxy misconfiguration
            # from banning our own reverse proxy and taking the site down.
            return False, f"`{normalized}` je privátní/vyhrazená adresa — nebanuju."
        if normalized in self._cache:
            return False, f"`{normalized}` už na banlistu je."

        expires_at = datetime.now(UTC) + duration if duration else None
        cf_rule_id = None
        if push_to_cloudflare:
            cf_rule_id = await self.cloudflare.block_ip(
                normalized, f"VSB bot: {reason} ({added_by})"
            )

        await IPBanQueries.add(
            database_service.pool,
            ip=normalized,
            reason=reason,
            added_by=added_by,
            expires_at=expires_at,
            cf_rule_id=cf_rule_id,
        )
        self._cache.add(normalized)

        where = "lokálně + Cloudflare" if cf_rule_id else "lokálně"
        when = "trvale" if expires_at is None else f"do {expires_at:%d.%m.%Y %H:%M} UTC"
        await self._log(
            "🚫 IP zablokována",
            f"`{normalized}` — {reason}",
            {"Kde": where, "Doba": when, "Přidal": added_by},
        )
        return True, f"`{normalized}` zablokována {where}, {when}."

    async def unban(self, ip: str) -> tuple[bool, str]:
        normalized = normalize_ip(ip) or ip
        row = await IPBanQueries.remove(database_service.pool, normalized)
        self._cache.discard(normalized)
        if row is None:
            return False, f"`{normalized}` na banlistu nebyla."
        if row.get("cf_rule_id"):
            await self.cloudflare.unblock(row["cf_rule_id"])
        await self._log("✅ IP odblokována", f"`{normalized}`", {"Původní důvod": row["reason"]})
        return True, f"`{normalized}` odblokována."

    async def on_abuse_detected(self, ip: str | None, hits: int, window_s: int) -> None:
        """
        Called by the webserver when an IP crosses the abuse threshold.

        Auto-bans are **permanent**, by the owner's decision (2026-07-29). They used
        to last 24 hours, on the grounds that the threshold could trip on a shared NAT
        or a school proxy, and a permanent automatic ban would cut off a whole building
        without anyone noticing.

        That risk remains; it is just handled differently now: the ban is visible
        in the admin panel (`/administrace/banlist`), can be lifted with one
        click, and `is_bannable()` still refuses private and reserved ranges,
        so our own reverse proxy cannot be banned. If the threshold turns out to
        trip on a university range, that range belongs on an exception list,
        not back on temporary bans, which only hid the problem for a day.
        """
        if not ip or not is_bannable(ip):
            return
        ok, msg = await self.ban(
            ip,
            reason=f"Automaticky: {hits} požadavků za {window_s}s",
            added_by="auto",
            duration=None,
        )
        logger.warning("[IPBan] auto-ban %s: %s", ip, msg if ok else f"přeskočeno ({msg})")

    async def _purge_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(PURGE_INTERVAL_SECONDS)
                expired = await IPBanQueries.purge_expired(database_service.pool)
                for row in expired:
                    self._cache.discard(row["ip"])
                    if row.get("cf_rule_id"):
                        await self.cloudflare.unblock(row["cf_rule_id"])
                if expired:
                    logger.info("[IPBan] %d banů vypršelo", len(expired))

                # Re-read the whole banlist so the cache is self-healing.
                #
                # The cache is what the middleware actually enforces, and until
                # now it only ever changed in-process. Any divergence from the
                # table — a failed write, a manual DB edit, a second process —
                # was therefore permanent until a restart, silently keeping an
                # IP blocked with no row to explain why. Reloading turns that
                # into a problem that fixes itself within one interval.
                before = self._cache
                await self.reload_cache()
                drifted = before ^ self._cache
                if drifted:
                    logger.warning(
                        "[IPBan] cache se rozešla s databází, srovnáno: %s",
                        ", ".join(sorted(drifted)[:10]),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[IPBan] purge loop: %s", e)

    async def _log(self, title: str, description: str, fields: dict[str, str]) -> None:
        if not self.embed_logger:
            return
        try:
            from bot.services.logging_service import LogLevel

            await self.embed_logger.log_custom(
                service="Security",
                title=title,
                description=description,
                level=LogLevel.WARNING,
                fields=fields,
            )
        except Exception as e:
            logger.debug("[IPBan] log failed: %s", e)


_service: IPBanService | None = None


def get_ip_ban_service() -> IPBanService | None:
    return _service


def set_ip_ban_service(service: IPBanService) -> None:
    global _service
    _service = service
