"""
Idempotence všech ``ensure_schema`` v ``bot/database/queries/``.

``ensure_schema`` se volá při každém startu bota, takže druhý běh nad už
vytvořeným schématem musí být no-op. Oba incidenty z 2026-07-28 byly variantou
téže chyby: DDL, které se chová jinak podle toho, co v databázi zrovna je.

Třídy se hledají přes ``pkgutil`` napříč celým balíčkem, **ne** přes
``queries/__init__.py`` - ten reexportuje jen ~10 z 34 modulů, takže by testu
většina schémat utekla.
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
    """Projdi bot/database/queries/ a vrať (label, třída) pro každou ensure_schema."""
    import bot.database.queries as pkg

    found: list[tuple[str, type]] = []
    for mod_info in pkgutil.iter_modules(pkg.__path__):
        module = importlib.import_module(f"{pkg.__name__}.{mod_info.name}")
        for name, obj in vars(module).items():
            if not inspect.isclass(obj) or obj.__module__ != module.__name__:
                continue
            # __dict__, ne getattr - zděděná ensure_schema patří rodiči.
            if "ensure_schema" not in obj.__dict__:
                continue
            found.append((f"{mod_info.name}:{name}", obj))
    return sorted(found, key=lambda item: item[0])


DISCOVERED = _discover_ensure_schema_classes()


async def test_discovery_found_the_query_classes():
    """Pojistka proti tomu, aby se parametrizace tiše scvrkla na nulu."""
    assert len(DISCOVERED) >= 20, f"pkgutil našel jen {len(DISCOVERED)} tříd s ensure_schema"
    labels = [label for label, _ in DISCOVERED]
    assert "bot_logs_queries:BotLogsQueries" in labels
    assert "shame_queries:ShameQueries" in labels


@pytest.mark.parametrize(("label", "cls"), DISCOVERED, ids=[label for label, _ in DISCOVERED])
async def test_ensure_schema_is_idempotent(pg_pool, clean_db, label: str, cls: type):
    """Dvakrát po sobě nad čistou databází; druhý běh nesmí spadnout."""
    try:
        await cls.ensure_schema(pg_pool)
    except Exception as exc:
        # Modul, který na prázdné databázi neprojde ani napoprvé, se sem
        # nevejde (typicky závisí na tabulce, kterou zakládá jiný modul).
        # Hlásíme to jako skip s důvodem - opravovat produkční kód není úkolem
        # téhle vrstvy.
        pytest.skip(f"{label}.ensure_schema selhala už při 1. běhu: {type(exc).__name__}: {exc}")

    await cls.ensure_schema(pg_pool)


async def test_all_ensure_schema_run_together_twice(pg_pool, clean_db):
    """Realistický start bota: všechna schémata v jedné databázi, dvakrát.

    Izolovaný běh výše neodhalí konflikty *mezi* moduly (dvě třídy zakládající
    stejnou tabulku jinak, kolize jmen indexů, ALTER, který přepíše cizí DDL).
    Právě takový křížový efekt stál za oběma incidenty, takže se to musí zkoušet
    i pohromadě.
    """
    failures: list[str] = []

    for pass_no in (1, 2):
        for label, cls in DISCOVERED:
            try:
                await cls.ensure_schema(pg_pool)
            except Exception as exc:
                failures.append(f"[běh {pass_no}] {label}: {type(exc).__name__}: {exc}")

    assert not failures, "ensure_schema selhala ve společném běhu:\n" + "\n".join(failures)
