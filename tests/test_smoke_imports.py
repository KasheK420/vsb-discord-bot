"""Smoke test: every module of the bot imports, and every cog is a real Cog.

Catches missing dependencies (e.g. a package dropped from requirements.lock),
circular imports and syntax errors in modules no unit test touches.
"""

from __future__ import annotations

import importlib
import inspect
from pathlib import Path

import pytest
from discord.ext import commands

ROOT = Path(__file__).resolve().parents[1]
MODULES = sorted(
    ".".join(path.relative_to(ROOT).with_suffix("").parts)
    for path in (ROOT / "bot").rglob("*.py")
    if path.name != "__init__.py"
)


def test_discovery_is_not_empty():
    assert len(MODULES) > 100
    assert "bot.main" in MODULES


@pytest.mark.parametrize("name", MODULES)
def test_module_imports(name: str):
    importlib.import_module(name)


@pytest.mark.parametrize("name", [m for m in MODULES if m.startswith("bot.cogs.")])
def test_every_cog_module_defines_a_cog(name: str):
    module = importlib.import_module(name)
    cogs = [
        obj
        for obj in vars(module).values()
        if inspect.isclass(obj)
        and issubclass(obj, commands.Cog)
        and obj is not commands.Cog
        and obj.__module__ == name
    ]
    assert cogs, f"{name} defines no commands.Cog subclass"
