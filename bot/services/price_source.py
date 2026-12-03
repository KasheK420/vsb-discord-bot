"""Bounded Kupi transport and row-preserving adapter around pinned vorava/kupiapi.

Upstream's synchronous HTTP has neither timeouts nor reliable error reporting,
and its detail-page title selector no longer matches Kupi. We fetch asynchronously,
then replay each validated singleton row into its real parser in a killable child.
No network request is made by the parser, and unrelated rows can never be zipped.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import unicodedata
from dataclasses import asdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from html import escape
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import aiohttp

from bot.utils.price_watch import Offer, offer_key

KUPIAPI_REVISION = "316503712b79daa1fbc9485a28ef4cbd6b01d080"
DEFAULT_LOCALITY = "9413950"
MAX_BYTES = 2_000_000
MAX_ROWS = 200


class PriceSourceError(RuntimeError):
    """Unusable source; callers must retain stale data and surface the error."""


def validate_product_url(url: str) -> str:
    """Return the canonical Kupi product URL or raise ValueError (SSRF guard: https, host and path pinned)."""
    if not isinstance(url, str) or len(url) > 250:
        raise ValueError("Použijte adresu produktu https://www.kupi.cz/sleva/produkt")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "www.kupi.cz"
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"/sleva/[a-z0-9]+(?:-[a-z0-9]+)*/?", parsed.path)
    ):
        raise ValueError("Povolena je jen přímá HTTPS adresa produktu na www.kupi.cz/sleva/")
    return f"https://www.kupi.cz{parsed.path.rstrip('/')}"


def _clean(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split()).strip(" /\u200b")


def _fold(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )


def _decimal(text: str) -> Decimal:
    match = re.fullmatch(r"\s*([0-9]+(?:[.,][0-9]{1,4})?)\s*(?:Kč|CZK)?\s*", _clean(text))
    if not match:
        raise PriceSourceError("Neznámý formát ceny Kupi")
    try:
        result = Decimal(match[1].replace(",", "."))
    except InvalidOperation as exc:
        raise PriceSourceError("Neplatná cena Kupi") from exc
    if not 0 < result <= 1_000_000:
        raise PriceSourceError("Cena Kupi mimo povolený rozsah")
    return result


def parse_amount(text: str) -> tuple[Decimal | None, int]:
    amount = _clean(text).casefold()
    match = re.fullmatch(r"(?:(\d{1,2})\s*[x\u00d7]\s*)?(\d+(?:[.,]\d+)?)\s*(ml|l)", amount)
    if not match:
        return None, 1
    volume = Decimal(match[2].replace(",", ".")) / (1000 if match[3] == "ml" else 1)
    count = int(match[1] or 1)
    return (volume, count) if 0 < volume <= 50 and 1 <= count <= 99 else (None, 1)


def parse_validity(text: str, today: date, *, active: bool) -> tuple[date, date, bool]:
    matches = list(
        re.finditer(r"(?<!\d)(\d{1,2})\s*\.\s*(\d{1,2})\s*\.(?:\s*(20\d{2}))?", _clean(text))
    )
    if not 1 <= len(matches) <= 2:
        raise PriceSourceError("Neznámá platnost nabídky Kupi")

    def resolve(match: re.Match[str], anchor: date) -> date:
        years = [int(match[3])] if match[3] else [anchor.year - 1, anchor.year, anchor.year + 1]
        try:
            return min(
                (date(year, int(match[2]), int(match[1])) for year in years),
                key=lambda value: abs((value - anchor).days),
            )
        except ValueError as exc:
            raise PriceSourceError("Neplatné datum nabídky Kupi") from exc

    if len(matches) == 1:
        if not active or "do " not in _fold(_clean(text)):
            raise PriceSourceError("Neúplná platnost nabídky Kupi")
        return today, resolve(matches[0], today), True
    start = resolve(matches[0], today)
    end = resolve(matches[1], start)
    if not matches[1][3] and end < start:
        end = date(start.year + 1, end.month, end.day)
    if end < start or (end - start).days > 120:
        raise PriceSourceError("Nejasné období nabídky Kupi")
    return start, end, False


def _library_row(title: str, row: Any, url: str, locality: str) -> dict:
    # Scope the upstream replay to this process. Production only calls this in
    # its dedicated parser child; tests can also verify the exact pinned parser.
    import kupiapi.scraper as upstream  # type: ignore[import-untyped]

    singleton = f'<div class="group_discounts"><div class="product_name"><strong>{escape(title)}</strong></div><div class="discounts_table">{row}</div></div>'
    real_requests = upstream.requests

    def replay(request_url: str, **kwargs: Any) -> SimpleNamespace:
        if request_url != url or kwargs.get("cookies") != {"user_locality": locality}:
            raise PriceSourceError("Neočekávaný požadavek parseru kupiapi")
        return SimpleNamespace(status_code=200, content=singleton.encode("utf-8"), url=url)

    try:
        upstream.requests = SimpleNamespace(get=replay)
        parser = upstream.KupiScraper(locality_id=locality)
        result = json.loads(parser._KupiScraper__get_products_info(url, max_pages=1))
    finally:
        upstream.requests = real_requests
    if len(result) != 1 or any(
        len(result[0].get(key, [])) != 1 for key in ("shops", "prices", "amounts", "validities")
    ):
        raise PriceSourceError("Změna struktury parseru kupiapi")
    return result[0]


def parse_html(html: str, product_url: str, locality: str, today: date) -> list[Offer]:
    """Parse already bounded public HTML. This function performs no networking."""
    from bs4 import BeautifulSoup

    product_url = validate_product_url(product_url)
    if len(html.encode("utf-8")) > MAX_BYTES:
        raise PriceSourceError("Odpověď Kupi je příliš velká")
    soup = BeautifulSoup(html, "html.parser")
    groups = soup.select(".group_discounts")
    if not groups:
        raise PriceSourceError("Kupi nevrátilo rozpoznanou produktovou stránku")
    rows = soup.select(".group_discounts .discount_row")
    if len(rows) > MAX_ROWS:
        raise PriceSourceError("Příliš mnoho nabídek Kupi")
    if not rows:
        empty = soup.select_one(".group_discounts .no_discounts")
        if empty and re.search(r"(?:není|neni|nemá|nema|žádné|zadne)", _clean(empty.get_text())):
            return []
        raise PriceSourceError("Chybí nabídky i explicitní informace o prázdném výsledku")
    offers: dict[str, Offer] = {}
    for row in rows:
        group = row.find_parent(class_="group_discounts")
        title_node = group.select_one(".product_name h1, .product_name strong")
        if title_node is None:
            raise PriceSourceError("Chybí název produktu Kupi")
        title = _clean(title_node.get_text(" ", strip=True))
        if not 1 <= len(title) <= 200:
            raise PriceSourceError("Neplatný název produktu Kupi")
        parsed = _library_row(title, row, product_url, locality)
        if any(parsed[key][0] is None for key in ("shops", "prices", "amounts", "validities")):
            raise PriceSourceError("Neúplná nabídka Kupi")
        volume, count = parse_amount(parsed["amounts"][0])
        validity = row.select_one(".discounts_validity")
        start, end, inferred = parse_validity(
            parsed["validities"][0], today, active="valid_discount" in validity.get("class", [])
        )
        note_node = row.select_one(".discount_note")
        note = _clean(note_node.get_text(" ", strip=True)) if note_node else ""
        club_node = row.select_one(".discounts_club")
        club_text = _clean(club_node.get_text(" ", strip=True)) if club_node else ""
        if club_node:
            club = (
                "required" if re.search(r"(?:clen|klub|kart|club)", _fold(club_text)) else "unknown"
            )
        else:
            club = "not_required" if "only_discount" in row.get("class", []) else "unknown"
        if re.search(r"(?:kupon|aplikac|nakupu nad|pri nakupu|odberu|mnozstev)", _fold(note)):
            club = "unknown"  # Preserve unparsed material purchase restrictions.
        variant = None
        if note and re.search(
            r"(?:ruzne druhy|vybrane druhy|original|originalni|zero|bez cukru)", _fold(note)
        ):
            variant = (
                "assorted:" if re.search(r"(?:ruzne|vybrane) druhy", _fold(note)) else "variant:"
            ) + _fold(note)
        original_node = row.select_one(
            "del.original_price, .discount_original_price, .discount_price_original"
        )
        original = _decimal(original_node.get_text(" ", strip=True)) if original_node else None
        percentage_node = row.select_one(".discount_percentage")
        percentage_match = (
            re.search(r"(\d+(?:[.,]\d+)?)\s*%", percentage_node.get_text())
            if percentage_node
            else None
        )
        percentage = Decimal(percentage_match[1].replace(",", ".")) if percentage_match else None
        shop = _clean(parsed["shops"][0])
        if not shop or len(shop) > 250:
            raise PriceSourceError("Neplatný obchod Kupi")
        offer = Offer(
            product_key=product_url.rsplit("/", 1)[1],
            shop=shop,
            price_czk=_decimal(parsed["prices"][0]),
            volume_l=volume,
            pack_count=count,
            valid_from=start,
            valid_to=end,
            club_condition=club,
            conditions="; ".join(x for x in (note, club_text) if x),
            source_url=product_url,
            locality=locality,
            original_price_czk=original,
            reported_discount_pct=percentage,
            title=title,
            variant=variant,
            reference_source="kupi" if original is not None else None,
            valid_from_inferred=inferred,
        )
        offers[offer_key(offer)] = offer
    return list(offers.values())


def _restore_offer(data: dict) -> Offer:
    for key in ("price_czk", "volume_l", "original_price_czk", "reported_discount_pct"):
        if data[key] is not None:
            data[key] = Decimal(data[key])
    for key in ("valid_from", "valid_to"):
        data[key] = date.fromisoformat(data[key])
    return Offer(**data)


class KupiPriceSource:
    """Downloads a Kupi product page and parses it in a killable child process."""

    def __init__(self, *, total_timeout: float = 25, max_bytes: int = MAX_BYTES):
        self.total_timeout, self.max_bytes = total_timeout, max_bytes

    async def _download(self, product_url: str, locality: str) -> tuple[str, str]:
        timeout = aiohttp.ClientTimeout(
            total=self.total_timeout, connect=min(8, self.total_timeout)
        )
        async with aiohttp.ClientSession(
            timeout=timeout, headers={"User-Agent": "Mozilla/5.0 (compatible; VSB-price-watch/1.0)"}
        ) as session:
            url = product_url
            for _ in range(4):
                async with session.get(
                    url, cookies={"user_locality": locality}, allow_redirects=False
                ) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        try:
                            url = validate_product_url(
                                urljoin(url, response.headers.get("Location", ""))
                            )
                        except ValueError as exc:
                            raise PriceSourceError(
                                "Kupi přesměrovalo mimo povolený produkt"
                            ) from exc
                        continue
                    if response.status != 200:
                        raise PriceSourceError(f"Kupi HTTP {response.status}")
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        body.extend(chunk)
                        if len(body) > self.max_bytes:
                            raise PriceSourceError("Odpověď Kupi je příliš velká")
                    try:
                        return body.decode("utf-8"), url
                    except UnicodeDecodeError as exc:
                        raise PriceSourceError("Neznámé kódování odpovědi Kupi") from exc
        raise PriceSourceError("Příliš mnoho přesměrování Kupi")

    async def _parse_worker(self, html: str, url: str, locality: str, today: date) -> list[Offer]:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "bot.services.price_source",
            "--parse-worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(Path(__file__).resolve().parents[2]),
        )
        try:
            payload = json.dumps(
                {"html": html, "url": url, "locality": locality, "today": today.isoformat()},
                ensure_ascii=False,
            ).encode()
            stdout, _ = await process.communicate(payload)
            if process.returncode != 0 or len(stdout) > MAX_BYTES:
                raise PriceSourceError("Parser Kupi selhal; data nejsou dostupná")
            try:
                return [_restore_offer(item) for item in json.loads(stdout)]
            except (ValueError, TypeError, KeyError) as exc:
                raise PriceSourceError("Neplatný výstup parseru Kupi") from exc
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise

    async def fetch_offers(self, product_url: str, locality: str = DEFAULT_LOCALITY) -> list[Offer]:
        product_url = validate_product_url(product_url)
        if not re.fullmatch(r"[0-9]{1,12}", locality):
            raise ValueError("Neplatná lokalita Kupi")
        try:
            async with asyncio.timeout(self.total_timeout):
                html, url = await self._download(product_url, locality)
                return await self._parse_worker(
                    html, url, locality, datetime.now(ZoneInfo("Europe/Prague")).date()
                )
        except TimeoutError as exc:
            raise PriceSourceError("Kupi překročilo celkový časový limit (timeout)") from exc
        except (aiohttp.ClientError, OSError) as exc:
            raise PriceSourceError("Kupi není dostupné kvůli chybě spojení") from exc


async def fetch_offers(product_url: str, locality: str = DEFAULT_LOCALITY) -> list[Offer]:
    return await KupiPriceSource().fetch_offers(product_url, locality)


if __name__ == "__main__" and "--parse-worker" in sys.argv:
    try:
        request = json.loads(sys.stdin.buffer.read(MAX_BYTES + 10000))
        result = parse_html(
            request["html"],
            request["url"],
            request["locality"],
            date.fromisoformat(request["today"]),
        )
        sys.stdout.buffer.write(
            json.dumps(
                [asdict(offer) for offer in result], default=str, ensure_ascii=False
            ).encode()
        )
    except Exception:
        sys.exit(1)
