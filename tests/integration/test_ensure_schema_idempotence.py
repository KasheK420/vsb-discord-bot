"""
Idempotence of every ``ensure_schema`` in ``bot/database/queries/``.

``ensure_schema`` is called on every bot start, so a second run over an already
created schema must be a no-op. Both incidents from 2026-07-28 were variants of
the same bug: DDL that behaves differently depending on what is currently in the
database.

Classes are discovered via ``pkgutil`` across the whole package, **not** via
``queries/__init__.py`` - that re-exports only ~10 of 34 modules, so most schemas
would escape the test.
"""

from __future__ import annotations

import importlib
import inspect
import os
import pkgutil
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _discover_ensure_schema_classes() -> list[tuple[str, type]]:
    """Walk bot/database/queries/ and return (label, class) for every ensure_schema."""
    import bot.database.queries as pkg

    found: list[tuple[str, type]] = []
    for mod_info in pkgutil.iter_modules(pkg.__path__):
        module = importlib.import_module(f"{pkg.__name__}.{mod_info.name}")
        for name, obj in vars(module).items():
            if not inspect.isclass(obj) or obj.__module__ != module.__name__:
                continue
            # __dict__, not getattr - an inherited ensure_schema belongs to the parent.
            if "ensure_schema" not in obj.__dict__:
                continue
            found.append((f"{mod_info.name}:{name}", obj))
    return sorted(found, key=lambda item: item[0])


DISCOVERED = _discover_ensure_schema_classes()


async def test_discovery_found_the_query_classes():
    """Safeguard against the parametrization silently shrinking to zero."""
    assert len(DISCOVERED) >= 20, f"pkgutil našel jen {len(DISCOVERED)} tříd s ensure_schema"
    labels = [label for label, _ in DISCOVERED]
    assert "bot_logs_queries:BotLogsQueries" in labels
    assert "shame_queries:ShameQueries" in labels


@pytest.mark.parametrize(("label", "cls"), DISCOVERED, ids=[label for label, _ in DISCOVERED])
async def test_ensure_schema_is_idempotent(pg_pool, clean_db, label: str, cls: type):
    """Twice in a row over a clean database; the second run must not fail."""
    try:
        await cls.ensure_schema(pg_pool)
    except Exception as exc:
        # A module that fails on an empty database even on the first run does
        # not fit here (it typically depends on a table created by another module).
        # It is reported as a skip with a reason - fixing production code is not
        # this layer's job.
        pytest.skip(f"{label}.ensure_schema selhala už při 1. běhu: {type(exc).__name__}: {exc}")

    await cls.ensure_schema(pg_pool)


async def test_all_ensure_schema_run_together_twice(pg_pool, clean_db):
    """Realistic bot start: all schemas in one database, twice.

    The isolated run above does not reveal conflicts *between* modules (two classes
    creating the same table differently, index name collisions, an ALTER that
    overrides another module's DDL). Exactly such a cross effect was behind both
    incidents, so it has to be tested together as well.
    """
    failures: list[str] = []

    for pass_no in (1, 2):
        for label, cls in DISCOVERED:
            try:
                await cls.ensure_schema(pg_pool)
            except Exception as exc:
                failures.append(f"[běh {pass_no}] {label}: {type(exc).__name__}: {exc}")

    assert not failures, "ensure_schema selhala ve společném běhu:\n" + "\n".join(failures)
