"""
tests/conftest.py

Sdílené fixtury pro integrační vrstvu, která běží proti **skutečnému**
PostgreSQL serveru (ne proti mockům).

Proč to existuje
----------------
Unit testy v ``tests/`` běží bez databáze a tím pádem nikdy neuvidí, jak se
produkční SQL chová proti reálnému schématu. Dvě tiché produkční havárie
z 28. 7. 2026 byly přesně tohoto druhu:

* ``bot_logs`` existovala se **starým** schématem, ``CREATE TABLE IF NOT
  EXISTS`` se tiše přeskočil a log sink zahazoval každou dávku;
* ``shame_stats`` měla z legacy schématu **cizí klíč na ``users(id)``**, takže
  moderace selhala u každého neověřeného uživatele.

Obojí je chyba ve *schématu a omezeních*, ne v Pythonu - chytí ji jen skutečná
databáze.

Jak to spustit
--------------
Integrační testy jsou v ``pyproject.toml`` vyloučené z výchozího běhu
(``addopts = "-m 'not integration'"``), takže obyčejný ``pytest`` zůstává
rychlý. Zapnou se explicitně::

    docker run -d --name pg-itest -p 127.0.0.1:5433:5432 \\
        -e POSTGRES_USER=itest -e POSTGRES_PASSWORD=itest \\
        -e POSTGRES_DB=vsb_bot_test postgres:15-alpine

    TEST_DATABASE_URL=postgresql://itest:itest@127.0.0.1:5433/vsb_bot_test \\
        pytest -m integration

Bez ``TEST_DATABASE_URL`` se testy přeskočí pouze lokálně. V CI nebo při
nastavené, ale nedostupné URL sonda tvrdě selže, aby neúspěch neprošel zeleně.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest
import pytest_asyncio

# Repo root na sys.path, aby šlo importovat ``bot.*`` i při spuštění odjinud
# (zbytek testů to dělá per-file; tady to stačí jednou).
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# --------------------------------------------------------------------------- #
# Pojistka proti smazání produkční databáze
# --------------------------------------------------------------------------- #
#
# ``clean_db`` dělá DROP SCHEMA public CASCADE. Kdyby TEST_DATABASE_URL někdy
# ukázala na ostrou databázi, byla by to katastrofa - proto se cíl kontroluje a
# při podezření se testy NEpřeskočí, ale tvrdě spadnou. Přeskočení by problém
# schovalo.
_FORBIDDEN_DB_NAMES = frozenset({"db", "vsb_bot", "vsb_discord", "postgres", "template1"})


class UnsafeTestDatabase(RuntimeError):
    """TEST_DATABASE_URL nevypadá jako jednorázová testovací databáze."""


class IntegrationDatabaseUnavailable(RuntimeError):
    """Povinná integrační databáze není dostupná."""


def _database_url() -> str | None:
    return (os.getenv("TEST_DATABASE_URL") or "").strip() or None


def _guard_disposable(url: str) -> None:
    """Ověř, že URL míří na zahoditelnou databázi (jméno musí obsahovat 'test')."""
    name = (urlparse(url).path or "").lstrip("/")
    if not name or name.lower() in _FORBIDDEN_DB_NAMES or "test" not in name.lower():
        raise UnsafeTestDatabase(
            f"TEST_DATABASE_URL ukazuje na databázi {name or '<bez názvu>'!r}. "
            f"Integrační fixtura clean_db provádí DROP SCHEMA public CASCADE, "
            f"takže cílová databáze musí mít v názvu 'test' a nesmí to být žádná "
            f"z {sorted(_FORBIDDEN_DB_NAMES)}. Použij jednorázový kontejner, "
            f"ne sdílený server."
        )


async def _ping(url: str) -> None:
    import asyncpg  # lazy: ať tenhle conftest nikdy nerozbije unit testy

    conn = await asyncpg.connect(url, timeout=5)
    try:
        await conn.fetchval("SELECT 1")
    finally:
        await conn.close()


_UNSET = object()
_probe_cache: object = _UNSET


def _skip_reason() -> str | None:
    """Lokálně vrátí skip bez URL, jinak vyžaduje dostupnou databázi.

    Sonda se dělá jednou za session a výsledek se cachuje - jinak by každý
    test platil connect/close navíc.
    """
    global _probe_cache
    if _probe_cache is not _UNSET:
        return _probe_cache  # type: ignore[return-value]

    url = _database_url()
    if not url:
        if (os.getenv("CI") or "").strip().lower() in {"1", "true", "yes"}:
            raise IntegrationDatabaseUnavailable(
                "CI vyžaduje nastavenou TEST_DATABASE_URL pro PostgreSQL integration testy."
            )
        reason: str | None = (
            "TEST_DATABASE_URL není nastavená - integrační testy proti "
            "skutečnému Postgresu se přeskakují."
        )
    else:
        _guard_disposable(url)  # záměrně NEchytáme: špatný cíl musí spadnout
        try:
            asyncio.run(_ping(url))
            reason = None
        except Exception as exc:
            raise IntegrationDatabaseUnavailable(
                "Nastavená TEST_DATABASE_URL je nedostupná; "
                f"PostgreSQL sonda selhala ({type(exc).__name__})."
            ) from None
    _probe_cache = reason
    return reason


# --------------------------------------------------------------------------- #
# Fixtury
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _ai_public_everywhere(request, monkeypatch):
    """Mention tests predate the public-reply allowlist and use arbitrary ids.

    The allowlist itself is tested in tests/test_ai_channels.py, which opts
    out with ``@pytest.mark.real_ai_allowlist``.
    """
    if request.node.get_closest_marker("real_ai_allowlist"):
        return
    try:
        from bot.cogs.ai import AICog
    except Exception:
        return
    monkeypatch.setattr(AICog, "_public_ai_allowed", lambda self, channel: True)


@pytest.fixture(scope="session")
def pg_url() -> str:
    """URL testovací DB; přeskočí jen lokálně bez URL, ostatní chyby shodí."""
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    url = _database_url()
    assert url is not None  # zaručeno _skip_reason()
    return url


@pytest_asyncio.fixture
async def pg_pool(pg_url: str):
    """asyncpg pool proti TEST_DATABASE_URL.

    Function-scoped záměrně: pool musí žít ve stejné event loop jako test a
    ``clean_db`` mezitím pod ním podřezává schéma, takže sdílení connectionů
    mezi testy by jen zvyšovalo riziko zavlečeného stavu.
    """
    import asyncpg

    pool = await asyncpg.create_pool(pg_url, min_size=1, max_size=4, command_timeout=15)
    try:
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def clean_db(pg_pool):
    """Prázdné ``public`` schéma před každým testem.

    DROP + CREATE je hrubé, ale je to jediná varianta, která spolehlivě smaže i
    to, co produkční ``ensure_schema`` vyrobí mimo tabulky (sekvence, indexy,
    constrainty) - a přesně o ty tady jde. Uklízí se *před* testem, aby po
    případném pádu zůstal stav k prohlédnutí.
    """
    async with pg_pool.acquire() as conn:
        await conn.execute("DROP SCHEMA IF EXISTS public CASCADE;")
        await conn.execute("CREATE SCHEMA public;")
        await conn.execute("GRANT ALL ON SCHEMA public TO CURRENT_USER;")
        await conn.execute("GRANT ALL ON SCHEMA public TO public;")
    yield pg_pool
