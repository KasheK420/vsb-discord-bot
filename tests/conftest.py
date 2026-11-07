"""
tests/conftest.py

Shared fixtures for the integration layer, which runs against a **real**
PostgreSQL server (not mocks).

Why this exists
---------------
The unit tests in ``tests/`` run without a database and therefore never see
how production SQL behaves against the real schema. Two silent production
failures on 2026-07-28 were exactly of this kind:

* ``bot_logs`` existed with the **old** schema, ``CREATE TABLE IF NOT
  EXISTS`` was silently skipped and the log sink dropped every batch;
* ``shame_stats`` carried a **foreign key to ``users(id)``** from the legacy
  schema, so moderation failed for every unverified user.

Both are bugs in the *schema and constraints*, not in Python; only a real
database catches them.

How to run it
-------------
Integration tests are excluded from the default run in ``pyproject.toml``
(``addopts = "-m 'not integration'"``), so plain ``pytest`` stays fast. Enable
them explicitly::

    docker run -d --name pg-itest -p 127.0.0.1:5433:5432 \\
        -e POSTGRES_USER=itest -e POSTGRES_PASSWORD=itest \\
        -e POSTGRES_DB=vsb_bot_test postgres:15-alpine

    TEST_DATABASE_URL=postgresql://itest:itest@127.0.0.1:5433/vsb_bot_test \\
        pytest -m integration

Without ``TEST_DATABASE_URL`` the tests are skipped, but only locally. In CI, or
with a URL that is set but unreachable, the probe fails hard so a failure cannot
pass as green.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest
import pytest_asyncio

# Repo root on sys.path so ``bot.*`` imports work even when run from elsewhere
# (the other tests do this per file; here once is enough).
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# --------------------------------------------------------------------------- #
# Safeguard against wiping the production database
# --------------------------------------------------------------------------- #
#
# ``clean_db`` runs DROP SCHEMA public CASCADE. If TEST_DATABASE_URL ever pointed
# at a live database, it would be a disaster, so the target is checked and on
# suspicion the tests are NOT skipped but fail hard. Skipping would hide the
# problem.
_FORBIDDEN_DB_NAMES = frozenset({"db", "vsb_bot", "vsb_discord", "postgres", "template1"})


class UnsafeTestDatabase(RuntimeError):
    """TEST_DATABASE_URL does not look like a disposable test database."""


class IntegrationDatabaseUnavailable(RuntimeError):
    """The required integration database is not available."""


def _database_url() -> str | None:
    return (os.getenv("TEST_DATABASE_URL") or "").strip() or None


def _guard_disposable(url: str) -> None:
    """Check that the URL targets a disposable database (name must contain 'test')."""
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
    import asyncpg  # lazy: this conftest must never break the unit tests

    conn = await asyncpg.connect(url, timeout=5)
    try:
        await conn.fetchval("SELECT 1")
    finally:
        await conn.close()


_UNSET = object()
_probe_cache: object = _UNSET


def _skip_reason() -> str | None:
    """Locally return a skip reason without a URL, otherwise require a reachable DB.

    The probe runs once per session and the result is cached; otherwise every
    test would pay for an extra connect/close.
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
        _guard_disposable(url)  # deliberately NOT caught: a wrong target must fail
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
# Fixtures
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
    """Test DB URL; skips only locally without a URL, other errors fail the run."""
    reason = _skip_reason()
    if reason:
        pytest.skip(reason)
    url = _database_url()
    assert url is not None  # guaranteed by _skip_reason()
    return url


@pytest_asyncio.fixture
async def pg_pool(pg_url: str):
    """asyncpg pool against TEST_DATABASE_URL.

    Function-scoped on purpose: the pool must live in the same event loop as the
    test, and ``clean_db`` pulls the schema out from under it in between, so
    sharing connections across tests would only raise the risk of leaked state.
    """
    import asyncpg

    pool = await asyncpg.create_pool(pg_url, min_size=1, max_size=4, command_timeout=15)
    try:
        yield pool
    finally:
        await pool.close()


@pytest_asyncio.fixture
async def clean_db(pg_pool):
    """An empty ``public`` schema before every test.

    DROP + CREATE is blunt, but it is the only option that reliably removes what
    production ``ensure_schema`` creates outside tables too (sequences, indexes,
    constraints), and those are exactly what matters here. Cleanup happens
    *before* the test so that after a failure the state remains for inspection.
    """
    async with pg_pool.acquire() as conn:
        await conn.execute("DROP SCHEMA IF EXISTS public CASCADE;")
        await conn.execute("CREATE SCHEMA public;")
        await conn.execute("GRANT ALL ON SCHEMA public TO CURRENT_USER;")
        await conn.execute("GRANT ALL ON SCHEMA public TO public;")
    yield pg_pool
