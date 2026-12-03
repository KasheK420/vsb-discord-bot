"""Environment parsing helpers in ``bot.utils.config``."""

import pytest

from bot.utils.config import _env_float, _env_int


def test_env_int_unset_uses_default(monkeypatch):
    monkeypatch.delenv("X_TEST_INT", raising=False)
    assert _env_int("X_TEST_INT", 7) == 7


@pytest.mark.parametrize("blank", ["", "   "])
def test_env_int_blank_uses_default(monkeypatch, blank):
    # `NAME=` in .env (copied from .env.example) must not crash the import.
    monkeypatch.setenv("X_TEST_INT", blank)
    assert _env_int("X_TEST_INT", 7) == 7


def test_env_int_parses_value(monkeypatch):
    monkeypatch.setenv("X_TEST_INT", " 42 ")
    assert _env_int("X_TEST_INT", 7) == 42


def test_env_int_garbage_fails_fast(monkeypatch):
    monkeypatch.setenv("X_TEST_INT", "abc")
    with pytest.raises(ValueError):
        _env_int("X_TEST_INT", 7)


def test_env_float(monkeypatch):
    monkeypatch.setenv("X_TEST_FLOAT", "")
    assert _env_float("X_TEST_FLOAT", 0.85) == 0.85
    monkeypatch.setenv("X_TEST_FLOAT", "0.5")
    assert _env_float("X_TEST_FLOAT", 0.85) == 0.5
