from __future__ import annotations

import traceback

import pytest

import conftest as integration_fixtures

# ruff: noqa: I001 -- isort classifies root conftest as first-party via src_paths.


@pytest.fixture(autouse=True)
def _reset_probe_cache(monkeypatch):
    monkeypatch.setattr(integration_fixtures, "_probe_cache", integration_fixtures._UNSET)


def test_local_without_database_url_is_the_only_skip_case(monkeypatch):
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.delenv("CI", raising=False)

    reason = integration_fixtures._skip_reason()

    assert reason is not None
    assert "TEST_DATABASE_URL" in reason


def test_ci_without_database_url_is_a_hard_failure(monkeypatch):
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("CI", "true")

    with pytest.raises(RuntimeError, match=r"CI.*TEST_DATABASE_URL"):
        integration_fixtures._skip_reason()


@pytest.mark.parametrize("ci_value", [None, "true"])
def test_configured_unreachable_database_is_a_secret_safe_hard_failure(monkeypatch, ci_value):
    secret = "never-print-this-password"
    url = f"postgresql://itest:{secret}@127.0.0.1:1/vsb_bot_test"
    monkeypatch.setenv("TEST_DATABASE_URL", url)
    if ci_value is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci_value)

    async def unreachable(configured_url):
        raise OSError(f"cannot connect to {configured_url}")

    monkeypatch.setattr(integration_fixtures, "_ping", unreachable)

    with pytest.raises(RuntimeError) as captured:
        integration_fixtures._skip_reason()

    rendered = "".join(traceback.format_exception(captured.type, captured.value, captured.tb))
    assert "nedostup" in rendered.lower()
    assert secret not in rendered
    assert url not in rendered
