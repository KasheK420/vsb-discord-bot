import asyncio
from types import SimpleNamespace

import discord
import pytest

from bot.services.gif_service import GifClient
from bot.utils.price_gifs import KOFOLA_GIFS, MONSTER_GIFS, add_price_gif


def note(slug):
    return SimpleNamespace(offer=SimpleNamespace(source_url=f"https://www.kupi.cz/sleva/{slug}"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "slug,pool", [("energeticky-napoj-monster-energy", MONSTER_GIFS), ("kofola", KOFOLA_GIFS)]
)
async def test_thumbnail_uses_one_approved_product_gif_and_preserves_embed(slug, pool):
    class Client:
        async def curated_gif(self, candidates):
            assert set(candidates) == set(pool)
            return candidates[-1]

    embed = discord.Embed(title="Akce", description="Cena zůstává čitelná")
    embed.add_field(name="Monster", value="35 Kč, -30 %")
    embed.set_footer(text="cw:1 cw:2")
    await add_price_gif(embed, [note(slug)], Client())
    payload = embed.to_dict()
    assert payload["thumbnail"]["url"] == pool[-1]
    assert "image" not in payload
    assert payload["fields"] == [{"name": "Monster", "value": "35 Kč, -30 %", "inline": True}]
    assert payload["footer"]["text"] == "cw:1 cw:2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        None,
        "https://example.com/other.gif",
        "http://127.0.0.1/x.gif",
        "https://static.klipy.com/not-approved.gif",
    ],
)
async def test_empty_or_nonapproved_result_keeps_message_without_gif(url):
    class Client:
        async def curated_gif(self, candidates):
            return url

    embed = discord.Embed(title="Akce")
    before = embed.to_dict()
    await add_price_gif(embed, [note("kofola")], Client())
    assert embed.to_dict() == before


@pytest.mark.asyncio
async def test_timeout_and_provider_failure_do_not_modify_price_message(monkeypatch):
    class Slow:
        async def curated_gif(self, candidates):
            await asyncio.sleep(30)

    class Broken:
        async def curated_gif(self, candidates):
            raise RuntimeError("synthetic provider failure")

    monkeypatch.setattr("bot.utils.price_gifs.GIF_LOOKUP_TIMEOUT_S", 0.01)
    for client in (Slow(), Broken()):
        embed = discord.Embed(title="Akce")
        await asyncio.wait_for(add_price_gif(embed, [note("kofola")], client), timeout=0.5)
        assert "thumbnail" not in embed.to_dict()


@pytest.mark.asyncio
async def test_unrelated_product_never_requests_a_drink_gif():
    class Client:
        async def curated_gif(self, candidates):
            raise AssertionError("Unexpected GIF lookup")

    embed = discord.Embed(title="Jiný produkt")
    await add_price_gif(embed, [note("cola-jina-znacka")], Client())
    assert "thumbnail" not in embed.to_dict()


@pytest.mark.asyncio
async def test_gif_client_disabled_does_not_open_network(monkeypatch):
    def forbidden():
        raise AssertionError("disabled client opened network")

    monkeypatch.setattr("bot.services.gif_service.aiohttp.ClientSession", forbidden)
    assert await GifClient("").curated_gif(MONSTER_GIFS) is None


@pytest.mark.asyncio
async def test_non_http_gif_error_never_logs_key_bearing_url(monkeypatch, caplog):
    client = GifClient("synthetic-key")

    async def broken(*args):
        raise RuntimeError("https://api.klipy.com/v2/search?key=SYNTHETIC_SECRET")

    monkeypatch.setattr(client, "_get", broken)
    assert await client.search_gifs("kofola") == []
    assert "SYNTHETIC_SECRET" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,content_type,works",
    [
        (200, "image/gif", True),
        (200, "video/mp4", False),
        (302, "image/gif", False),
        (503, "image/gif", False),
    ],
)
async def test_curated_client_checks_media_without_redirect_or_key(
    monkeypatch, status, content_type, works
):
    calls = []

    class Response:
        def __init__(self):
            self.headers = {"Content-Type": content_type}

        async def __aenter__(self):
            self.status = status
            return self

        async def __aexit__(self, *args):
            return None

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def head(self, url, **kwargs):
            calls.append((url, kwargs))
            return Response()

    monkeypatch.setattr("bot.services.gif_service.aiohttp.ClientSession", Session)
    monkeypatch.setattr("bot.services.gif_service.random.choice", lambda pool: pool[-1])
    result = await GifClient("SYNTHETIC_SECRET").curated_gif(MONSTER_GIFS)
    assert result == (MONSTER_GIFS[-1] if works else None)
    assert calls[0][0] == MONSTER_GIFS[-1]
    assert calls[0][1]["allow_redirects"] is False
    assert "SYNTHETIC_SECRET" not in str(calls)


@pytest.mark.asyncio
async def test_curated_client_never_checks_arbitrary_urls(monkeypatch):
    def forbidden():
        raise AssertionError("arbitrary media URL opened network")

    monkeypatch.setattr("bot.services.gif_service.aiohttp.ClientSession", forbidden)
    assert (
        await GifClient("synthetic").curated_gif(
            (
                "http://localhost/x.gif",
                "https://user:pass@static.klipy.com/ii/x.gif",
                "https://other.example/x.gif",
            )
        )
        is None
    )
