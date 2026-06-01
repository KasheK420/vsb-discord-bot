# bot/services/search_service.py
"""
Keyless, graceful web/info search for the AI mention handler.

Strategy (no API keys, all best-effort):
  1) DuckDuckGo Instant Answer API — returns an Abstract for many factual queries.
  2) Wikipedia REST summary (cs first, then en) as a fallback when DDG is empty.

Public API:
  async def search_web(query) -> dict | None
      Returns {"title", "summary", "url"} on a hit, or None when nothing usable
      was found / on any transport error. NEVER raises.

Everything is wrapped in try/except with short timeouts so a slow or broken
upstream can never block the Discord event loop for long.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote

import aiohttp

logger = logging.getLogger(__name__)

# Network timeout (seconds) shared by all upstream calls.
_TIMEOUT = 8

DDG_URL = "https://api.duckduckgo.com/"
WIKI_SUMMARY_URL = "https://{lang}.wikipedia.org/api/rest_v1/page/summary/{title}"

# Wikipedia languages to try, in order.
_WIKI_LANGS = ("cs", "en")


def _parse_ddg(data: dict[str, Any], query: str) -> dict[str, str] | None:
    """
    Pull a usable answer from a DuckDuckGo Instant Answer payload.
    Returns {"title", "summary", "url"} or None when there is no abstract.
    """
    if not isinstance(data, dict):
        return None
    abstract = (data.get("AbstractText") or data.get("Abstract") or "").strip()
    if not abstract:
        return None
    title = (data.get("Heading") or query or "").strip() or query
    url = (data.get("AbstractURL") or "").strip()
    return {"title": title, "summary": abstract, "url": url}


def _parse_wiki(data: dict[str, Any]) -> dict[str, str] | None:
    """
    Pull a usable answer from a Wikipedia REST summary payload.
    Returns {"title", "summary", "url"} or None when it is empty / a 'not found'
    or disambiguation stub.
    """
    if not isinstance(data, dict):
        return None
    # Wikipedia returns type "disambiguation" or "no-extract"/404 stubs we skip.
    if data.get("type") == "disambiguation":
        return None
    summary = (data.get("extract") or "").strip()
    if not summary:
        return None
    title = (data.get("title") or "").strip()
    url = ""
    content_urls = data.get("content_urls") or {}
    desktop = content_urls.get("desktop") or {}
    if isinstance(desktop, dict):
        url = (desktop.get("page") or "").strip()
    return {"title": title or summary[:60], "summary": summary, "url": url}


async def _fetch_json(
    session: aiohttp.ClientSession, url: str, *, params: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """GET a URL and parse JSON. Returns None on any non-200 / error."""
    try:
        async with session.get(url, params=params, timeout=_TIMEOUT) as resp:
            if resp.status != 200:
                return None
            # Wikipedia/DDG sometimes set a non-JSON content type; force parse.
            return await resp.json(content_type=None)
    except Exception as e:  # noqa: BLE001 - never propagate to the event loop
        logger.debug("search _fetch_json failed for %s: %s", url, e)
        return None


async def search_web(query: str) -> dict[str, str] | None:
    """
    Best-effort keyless web/info lookup.

    Tries DuckDuckGo Instant Answer first, then Wikipedia (cs, then en).
    Returns {"title", "summary", "url"} on the first hit, else None. Never raises.
    """
    q = (query or "").strip()
    if not q:
        return None

    try:
        async with aiohttp.ClientSession() as session:
            # 1) DuckDuckGo Instant Answer.
            ddg = await _fetch_json(
                session,
                DDG_URL,
                params={"q": q, "format": "json", "no_html": "1", "skip_disambig": "1"},
            )
            if ddg is not None:
                hit = _parse_ddg(ddg, q)
                if hit:
                    return hit

            # 2) Wikipedia REST summary fallback (cs, then en).
            title_path = quote(q.replace(" ", "_"), safe="")
            for lang in _WIKI_LANGS:
                wiki = await _fetch_json(
                    session, WIKI_SUMMARY_URL.format(lang=lang, title=title_path)
                )
                if wiki is not None:
                    hit = _parse_wiki(wiki)
                    if hit:
                        return hit
    except Exception as e:  # noqa: BLE001 - graceful, never raise to caller
        logger.debug("search_web failed for %r: %s", q, e)
        return None

    return None
