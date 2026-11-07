import asyncio
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.services import price_source as source
from bot.utils.price_watch import DEFAULT_KOFOLA_RULE, qualify_offer

URL = "https://www.kupi.cz/sleva/kofola"
TODAY = date(2026, 10, 29)
FIXTURES = Path(__file__).parent / "fixtures" / "kupi"


def test_actual_kupiapi_parser_preserves_row_conditions_pack_and_references():
    rows = source.parse_html(
        (FIXTURES / "rows.html").read_text(encoding="utf-8"), URL, "9413950", TODAY
    )
    assert len(rows) == 4
    assert rows[0].price_czk == D("21.90")
    assert rows[0].club_condition == "not_required"
    assert rows[1].volume_l == D("2") and rows[1].pack_count == 4
    assert rows[2].club_condition == "required"
    assert "klubu" in rows[2].conditions and "různé druhy" in rows[2].conditions
    assert rows[2].original_price_czk == D("50") and rows[2].reference_source == "kupi"
    assert rows[2].reported_discount_pct == D("30")
    assert rows[2].variant.startswith("assorted:")
    assert rows[3].club_condition == "unknown" and rows[3].variant is None
    assert qualify_offer(rows[3], DEFAULT_KOFOLA_RULE, [], TODAY) == []


def test_duplicate_html_is_deduplicated_without_merging_club_and_regular():
    html = (FIXTURES / "rows.html").read_text(encoding="utf-8")
    rows = source.parse_html(html + html, URL, "9413950", TODAY)
    assert len(rows) == 4
    assert len({x.club_condition for x in rows}) == 3


def test_dom_drift_and_http_error_pages_are_errors_empty_is_explicit():
    assert (
        source.parse_html(
            (FIXTURES / "empty.html").read_text(encoding="utf-8"), URL, "9413950", TODAY
        )
        == []
    )
    for html in ("<html>Access denied</html>", "<div class='group_discounts'>changed markup</div>"):
        with pytest.raises(source.PriceSourceError):
            source.parse_html(html, URL, "9413950", TODAY)


@pytest.mark.parametrize(
    "url",
    [
        "http://www.kupi.cz/sleva/kofola",
        "https://evil.example/sleva/kofola",
        "https://127.0.0.1/sleva/kofola",
        "https://localhost/sleva/kofola",
        "https://www.kupi.cz:443/sleva/kofola",
        "https://user@www.kupi.cz/sleva/kofola",
        "https://www.kupi.cz/sleva/kofola?url=https://evil.example",
        "kofola",
        "https://www.kupi.cz/hledej?f=kofola",
        "https://www.kupi.cz/sleva/%2e%2e",
        "https://www.kupi.cz/sleva/kofola#fragment",
    ],
)
def test_only_bounded_canonical_product_urls_allowed(url):
    with pytest.raises(ValueError):
        source.validate_product_url(url)
    assert source.validate_product_url(URL) == URL


@pytest.mark.parametrize(
    "text,today,start,end",
    [
        ("30. 12. - 5. 1.", date(2026, 12, 31), date(2026, 12, 30), date(2027, 1, 5)),
        ("30. 12. - 5. 1.", date(2027, 1, 1), date(2026, 12, 30), date(2027, 1, 5)),
        ("platí od 30. 12. 2026 do 5. 1. 2027", TODAY, date(2026, 12, 30), date(2027, 1, 5)),
    ],
)
def test_czech_validity_year_boundary(text, today, start, end):
    assert source.parse_validity(text, today, active=True)[:2] == (start, end)


def test_ambiguous_validity_is_an_error():
    with pytest.raises(source.PriceSourceError):
        source.parse_validity("do vyprodání zásob", TODAY, active=True)


class Response:
    def __init__(self, status=200, body=b"", headers=None, stall=False):
        self.status, self.headers, self.body, self.stall = status, headers or {}, body, stall
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def iter_chunked(self, _):
        if self.stall:
            await asyncio.sleep(10)
        yield self.body


class Session:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def get(self, *_, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert kwargs["cookies"] == {"user_locality": "9413950"}
        return self.response


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        Response(status=403),
        Response(status=302, headers={"Location": "https://127.0.0.1/"}),
        Response(body=b"x" * 101),
    ],
)
async def test_transport_failures_never_become_successful_empty(monkeypatch, response):
    monkeypatch.setattr(source.aiohttp, "ClientSession", lambda **_: Session(response))
    with pytest.raises(source.PriceSourceError):
        await source.KupiPriceSource(max_bytes=100).fetch_offers(URL)


@pytest.mark.asyncio
async def test_stalled_download_is_cancelled_by_total_deadline(monkeypatch):
    monkeypatch.setattr(source.aiohttp, "ClientSession", lambda **_: Session(Response(stall=True)))
    with pytest.raises(source.PriceSourceError, match=r"čas|timeout|deadline"):
        await source.KupiPriceSource(total_timeout=0.01).fetch_offers(URL)


@pytest.mark.asyncio
async def test_killable_parser_process_runs_real_library():
    rows = await source.KupiPriceSource()._parse_worker(
        (FIXTURES / "rows.html").read_text(encoding="utf-8"), URL, "9413950", TODAY
    )
    assert rows[1].pack_count == 4


@pytest.mark.asyncio
async def test_parser_deadline_kills_and_reaps_the_child(monkeypatch):
    class StalledProcess:
        returncode = None
        killed = False
        reaped = False

        async def communicate(self, _):
            await asyncio.sleep(10)

        def kill(self):
            self.killed = True

        async def wait(self):
            self.reaped = True
            self.returncode = -1

    process = StalledProcess()

    async def spawn(*_, **__):
        return process

    async def download(*_):
        return "<html/>", URL

    monkeypatch.setattr(source.asyncio, "create_subprocess_exec", spawn)
    adapter = source.KupiPriceSource(total_timeout=0.01)
    monkeypatch.setattr(adapter, "_download", download)
    with pytest.raises(source.PriceSourceError, match="timeout"):
        await adapter.fetch_offers(URL)
    assert process.killed and process.reaped
