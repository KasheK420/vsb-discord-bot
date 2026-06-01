"""
Unit tests for the pure, Discord/IO-free building blocks of the hardened
OAuth web server (bot/utils/webserver.py):

  * build_security_headers — baseline security headers, immutable defaults.
  * valid_callback_params  — quiet-400 gate for malformed CAS callbacks.
  * WebserverStats         — in-memory counters + sliding-window abuse
                             detection with alert cooldown (deterministic
                             given an injected clock).
  * format_daily_summary / format_abuse_alert — embed field builders.

These never touch Discord, aiohttp sockets, or the DB, so they run without
fixtures or an event loop.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_webserver.py -v
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.webserver import (  # noqa: E402
    SECURITY_HEADERS,
    WebserverStats,
    build_security_headers,
    format_abuse_alert,
    format_daily_summary,
    valid_callback_params,
)


# --------------------------------------------------------------------------- #
# build_security_headers
# --------------------------------------------------------------------------- #
def test_security_headers_contains_required_keys():
    h = build_security_headers()
    assert h["X-Content-Type-Options"] == "nosniff"
    assert h["X-Frame-Options"] == "DENY"
    assert "Referrer-Policy" in h


def test_security_headers_returns_fresh_copy():
    a = build_security_headers()
    a["X-Frame-Options"] = "SAMEORIGIN"
    # mutating the result must not pollute the module constant or next call
    assert SECURITY_HEADERS["X-Frame-Options"] == "DENY"
    assert build_security_headers()["X-Frame-Options"] == "DENY"


def test_security_headers_merges_extra_and_extra_wins():
    h = build_security_headers({"Content-Type": "text/plain", "X-Frame-Options": "X"})
    assert h["Content-Type"] == "text/plain"
    assert h["X-Frame-Options"] == "X"  # extra overrides baseline


# --------------------------------------------------------------------------- #
# valid_callback_params
# --------------------------------------------------------------------------- #
def test_valid_callback_params_happy():
    assert valid_callback_params("ST-123", "abcstate") is True


def test_valid_callback_params_missing():
    assert valid_callback_params(None, "s") is False
    assert valid_callback_params("t", None) is False
    assert valid_callback_params(None, None) is False


def test_valid_callback_params_blank_or_wrong_type():
    assert valid_callback_params("", "s") is False
    assert valid_callback_params("   ", "s") is False
    assert valid_callback_params("t", "  ") is False
    assert valid_callback_params(123, "s") is False
    assert valid_callback_params("t", ["s"]) is False


# --------------------------------------------------------------------------- #
# WebserverStats — counters
# --------------------------------------------------------------------------- #
def test_record_increments_totals_and_unique_ips():
    s = WebserverStats(abuse_threshold=1000)
    s.record("1.1.1.1", status=200, now=0)
    s.record("1.1.1.1", status=200, now=1)
    s.record("2.2.2.2", status=200, now=2)
    snap = s.snapshot()
    assert snap["total_hits"] == 3
    assert snap["unique_ips"] == 2


def test_record_counts_4xx():
    s = WebserverStats(abuse_threshold=1000)
    s.record("1.1.1.1", status=200, now=0)
    s.record("1.1.1.1", status=400, now=1)
    s.record("1.1.1.1", status=404, now=2)
    s.record("1.1.1.1", status=500, now=3)
    assert s.snapshot()["count_4xx"] == 2


def test_record_handles_missing_ip():
    s = WebserverStats(abuse_threshold=1000)
    assert s.record(None, status=200, now=0) is False
    snap = s.snapshot()
    assert snap["total_hits"] == 1
    assert snap["unique_ips"] == 0


def test_record_callback_success_fail():
    s = WebserverStats()
    s.record_callback(True)
    s.record_callback(True)
    s.record_callback(False)
    snap = s.snapshot()
    assert snap["callback_success"] == 2
    assert snap["callback_fail"] == 1


def test_reset_daily_clears_counters_but_keeps_config():
    s = WebserverStats(abuse_threshold=5)
    s.record("1.1.1.1", status=400, now=0)
    s.record_callback(True)
    s.reset_daily()
    snap = s.snapshot()
    assert snap == {
        "total_hits": 0,
        "unique_ips": 0,
        "count_4xx": 0,
        "callback_success": 0,
        "callback_fail": 0,
    }
    assert s.abuse_threshold == 5  # config preserved


# --------------------------------------------------------------------------- #
# WebserverStats — abuse detection
# --------------------------------------------------------------------------- #
def test_no_alert_below_threshold():
    s = WebserverStats(abuse_threshold=3, abuse_window_s=60)
    assert s.record("9.9.9.9", status=200, now=0) is False
    assert s.record("9.9.9.9", status=200, now=1) is False


def test_alert_fires_exactly_once_at_threshold():
    s = WebserverStats(abuse_threshold=3, abuse_window_s=60, alert_cooldown_s=600)
    assert s.record("9.9.9.9", status=200, now=0) is False  # 1
    assert s.record("9.9.9.9", status=200, now=1) is False  # 2
    assert s.record("9.9.9.9", status=200, now=2) is True   # 3 -> alert
    # subsequent hits within cooldown do not re-alert
    assert s.record("9.9.9.9", status=200, now=3) is False
    assert s.record("9.9.9.9", status=200, now=4) is False


def test_sliding_window_drops_old_hits():
    s = WebserverStats(abuse_threshold=3, abuse_window_s=10, alert_cooldown_s=600)
    s.record("9.9.9.9", status=200, now=0)
    s.record("9.9.9.9", status=200, now=1)
    # this hit is 20s later — the first two have aged out of the 10s window,
    # so we are only at 1 in-window request, no alert.
    assert s.record("9.9.9.9", status=200, now=21) is False


def test_alert_again_after_cooldown():
    s = WebserverStats(abuse_threshold=2, abuse_window_s=1000, alert_cooldown_s=100)
    s.record("9.9.9.9", status=200, now=0)
    assert s.record("9.9.9.9", status=200, now=1) is True   # first alert
    assert s.record("9.9.9.9", status=200, now=50) is False  # cooldown active
    # past cooldown and still over threshold -> alert again
    assert s.record("9.9.9.9", status=200, now=200) is True


def test_per_ip_isolation():
    s = WebserverStats(abuse_threshold=2, abuse_window_s=1000, alert_cooldown_s=600)
    assert s.record("1.1.1.1", status=200, now=0) is False
    # different IP — independent counter, should not alert
    assert s.record("2.2.2.2", status=200, now=1) is False
    assert s.record("1.1.1.1", status=200, now=2) is True


# --------------------------------------------------------------------------- #
# embed field builders
# --------------------------------------------------------------------------- #
def test_format_daily_summary_maps_all_fields():
    fields = format_daily_summary(
        {
            "total_hits": 1234,
            "unique_ips": 56,
            "count_4xx": 78,
            "callback_success": 9,
            "callback_fail": 1,
        }
    )
    assert fields["Total hits"] == "1234"
    assert fields["Unique IPs"] == "56"
    assert fields["4xx responses"] == "78"
    assert fields["CAS success"] == "9"
    assert fields["CAS failed"] == "1"


def test_format_daily_summary_tolerates_missing_keys():
    fields = format_daily_summary({})
    assert fields["Total hits"] == "0"
    assert fields["Unique IPs"] == "0"


def test_format_abuse_alert_fields():
    fields = format_abuse_alert("3.3.3.3", 60, 60)
    assert fields["Client IP"] == "3.3.3.3"
    assert "60" in fields["Requests"]
    assert "Action" in fields


def test_format_abuse_alert_handles_none_ip():
    fields = format_abuse_alert(None, 10, 30)
    assert fields["Client IP"] == "unknown"
