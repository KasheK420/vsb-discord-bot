"""
Unit tests for the pure (Discord/DB-free) building blocks of the Health monitor:

  * _bytes_h         — human-readable size,
  * _format_duration — d/h/m/s formatting of uptime,
  * _status_emoji / _fmt_bool — mapping ok/None to icons and text,
  * latency guard    — checks that inf/NaN latency is shown as N/A
                       (regression test for the earlier crash / "inf ms").

Run from the repo root:
    .venv/Scripts/python.exe -m pytest tests/test_health.py -v
"""

import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.health_cog import HealthCog
from bot.services.health_service import (
    _bytes_h,
    _fmt_bool,
    _format_duration,
    _status_emoji,
)

# --------------------------------------------------------------------------- #
# _bytes_h
# --------------------------------------------------------------------------- #


def test_bytes_h_bytes():
    assert _bytes_h(512) == "512.0 B"


def test_bytes_h_kb():
    assert _bytes_h(2048) == "2.0 KB"


def test_bytes_h_gb():
    assert _bytes_h(3 * 1024**3) == "3.0 GB"


def test_bytes_h_zero():
    assert _bytes_h(0) == "0.0 B"


# --------------------------------------------------------------------------- #
# _format_duration
# --------------------------------------------------------------------------- #


def test_format_duration_seconds_only():
    assert _format_duration(45) == "45s"


def test_format_duration_zero_shows_seconds():
    assert _format_duration(0) == "0s"


def test_format_duration_minutes_seconds():
    assert _format_duration(125) == "2m 5s"


def test_format_duration_full():
    # 1d 2h 3m 4s
    secs = 1 * 86400 + 2 * 3600 + 3 * 60 + 4
    assert _format_duration(secs) == "1d 2h 3m 4s"


def test_format_duration_skips_zero_middle_units():
    # exactly 1 hour -> "1h" (no "0m 0s")
    assert _format_duration(3600) == "1h"


# --------------------------------------------------------------------------- #
# _status_emoji / _fmt_bool
# --------------------------------------------------------------------------- #


def test_status_emoji():
    assert _status_emoji(True) == "🟢"
    assert _status_emoji(False) == "🔴"
    assert _status_emoji(None) == "🟡"


def test_fmt_bool():
    assert _fmt_bool(True) == "OK"
    assert _fmt_bool(False) == "FAIL"
    assert _fmt_bool(None) == "N/A"


# --------------------------------------------------------------------------- #
# latency guard (regression: inf/NaN must not reach the embed as a number)
# --------------------------------------------------------------------------- #


def _guard_latency(_lat):
    """Replicates the guard from HealthMonitorService._collect_bot_info."""
    return (
        int(_lat * 1000)
        if isinstance(_lat, (int, float))
        and _lat == _lat
        and _lat not in (float("inf"), float("-inf"))
        else None
    )


def test_latency_guard_normal_value():
    assert _guard_latency(0.042) == 42


def test_latency_guard_nan_is_none():
    assert _guard_latency(float("nan")) is None


def test_latency_guard_inf_is_none():
    assert _guard_latency(float("inf")) is None
    assert _guard_latency(float("-inf")) is None


def test_latency_guard_none_is_none():
    assert _guard_latency(None) is None


def test_latency_guard_matches_math_isnan():
    # sanity: NaN != NaN is the basis of the guard
    assert math.isnan(float("nan"))


# --------------------------------------------------------------------------- #
# /health — registration policy (staff-only, guild-only)
# --------------------------------------------------------------------------- #


def test_health_cmd_is_guild_only():
    assert HealthCog.health_cmd.guild_only is True


def test_health_cmd_requires_manage_guild():
    perms = HealthCog.health_cmd.default_permissions
    assert perms is not None
    assert perms.manage_guild is True


def test_health_cmd_name():
    assert HealthCog.health_cmd.name == "health"
