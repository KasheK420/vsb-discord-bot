"""
Unit tests for the /diag functest deep functional battery.

The functest itself drives REAL services/DB at runtime (and cleans up after
itself); what is unit-testable here is the *pure* aggregation/report logic plus
the safety-critical building blocks the battery asserts on:

  * CheckResult / FunctestRun accumulators + cleanup tracking,
  * summarize_functest (passed/failed/skipped, skips are not failures),
  * build_functest_report (stable order, footer, cleanup line),
  * the PII-safety regression that check #2 relies on (detect_pii must NOT flag
    @everyone / an IP / a bare numeric index),
  * the leveling roundtrip math (xp_to_level) that check #1 asserts,
  * the Groq budget read that check #9 asserts (pure cost math).

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_functest.py -v
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.diagnostics_cog import (  # noqa: E402
    FUNCTEST_CHECKS,
    FUNCTEST_LABELS,
    CheckResult,
    FunctestRun,
    build_functest_report,
    summarize_functest,
)
from bot.database.queries.economy_queries import xp_to_level  # noqa: E402
from bot.services.groq_usage_service import estimate_cost  # noqa: E402
from bot.services.smart_moderation_service import detect_pii  # noqa: E402


# --------------------------------------------------------------------------- #
# FunctestRun accumulator + cleanup tracking
# --------------------------------------------------------------------------- #


def test_functestrun_add_and_cleanup_tracking():
    run = FunctestRun()
    run.add("db_roundtrip", True, "ok")
    run.add("ai_chat", None, "skip")
    run.track_cleanup("xp_stats user 1")
    run.track_cleanup("tag __functest_tag__")
    assert len(run.results) == 2
    assert run.cleanup == ["xp_stats user 1", "tag __functest_tag__"]
    assert isinstance(run.results[0], CheckResult)
    assert run.results[0].key == "db_roundtrip"


def test_checkresult_default_detail_empty():
    r = CheckResult("webserver", False)
    assert r.detail == ""
    assert r.ok is False


# --------------------------------------------------------------------------- #
# summarize_functest
# --------------------------------------------------------------------------- #


def test_summarize_counts_pass_fail_skip():
    results = [
        CheckResult("a", True),
        CheckResult("b", True),
        CheckResult("c", False),
        CheckResult("d", None),
    ]
    s = summarize_functest(results)
    assert s["passed"] == 2
    assert s["failed"] == 1
    assert s["skipped"] == 1
    # total excludes skips
    assert s["total"] == 3
    assert s["all_ok"] is False


def test_summarize_all_ok_when_no_failures_even_with_skips():
    results = [CheckResult("a", True), CheckResult("b", None)]
    s = summarize_functest(results)
    assert s["all_ok"] is True
    assert s["failed"] == 0
    assert s["total"] == 1  # one skip does not count toward total


def test_summarize_empty():
    s = summarize_functest([])
    assert s == {"passed": 0, "failed": 0, "skipped": 0, "total": 0, "all_ok": True}


# --------------------------------------------------------------------------- #
# build_functest_report
# --------------------------------------------------------------------------- #


def test_report_lists_all_checks_in_fixed_order():
    results = [
        CheckResult("cogs_commands", True, ""),
        CheckResult("db_roundtrip", True, ""),
        CheckResult("webserver", True, ""),
    ]
    text, _ = build_functest_report(results)
    lines = text.splitlines()
    idx_db = next(i for i, ln in enumerate(lines) if FUNCTEST_LABELS["db_roundtrip"] in ln)
    idx_web = next(i for i, ln in enumerate(lines) if FUNCTEST_LABELS["webserver"] in ln)
    idx_cogs = next(i for i, ln in enumerate(lines) if FUNCTEST_LABELS["cogs_commands"] in ln)
    # db_roundtrip is first, cogs_commands is last in FUNCTEST_CHECKS
    assert idx_db < idx_web < idx_cogs


def test_report_footer_shows_passed_over_total():
    results = [
        CheckResult("db_roundtrip", True, "ok"),
        CheckResult("ai_chat", None, "skip"),
        CheckResult("webserver", False, "down"),
    ]
    text, summary = build_functest_report(results)
    assert "1/2 prošlo" in text
    assert "1 přeskočeno" in text
    # failed check label must appear in the footer
    assert FUNCTEST_LABELS["webserver"] in text
    assert summary["all_ok"] is False


def test_report_cleanup_line_present_when_cleanup_tracked():
    results = [CheckResult("db_roundtrip", True, "ok")]
    text, _ = build_functest_report(results, cleanup=["xp_stats user 1", "tag x"])
    assert "🧹 Úklid: 2" in text


def test_report_no_cleanup_line_when_empty():
    results = [CheckResult("db_roundtrip", True, "ok")]
    text, _ = build_functest_report(results, cleanup=[])
    assert "Úklid" not in text


def test_report_all_pass_has_no_failed_section():
    results = [CheckResult(k, True, "ok") for k, _ in FUNCTEST_CHECKS]
    text, summary = build_functest_report(results)
    assert summary["all_ok"] is True
    assert "selhalo" not in text
    assert "10/10 prošlo" in text


def test_report_includes_unknown_extra_keys_after_known():
    results = [
        CheckResult("db_roundtrip", True, ""),
        CheckResult("custom_extra", True, "navíc"),
    ]
    text, _ = build_functest_report(results)
    assert "custom_extra" in text


def test_functest_labels_cover_all_checks():
    # Every ordered check key must have a Czech label.
    assert set(FUNCTEST_LABELS) == {k for k, _ in FUNCTEST_CHECKS}
    assert len(FUNCTEST_CHECKS) == 10


# --------------------------------------------------------------------------- #
# Safety regression: check #2 (moderation PII classification) building block.
# These mirror exactly what _check_moderation asserts must stay safe.
# --------------------------------------------------------------------------- #


def test_pii_does_not_flag_everyone_mention():
    assert detect_pii("@everyone hej lidi") is False


def test_pii_does_not_flag_ip_address():
    assert detect_pii("server běží na 192.168.1.1 dnes") is False


def test_pii_does_not_flag_bare_numeric_index():
    assert detect_pii("moje číslo indexu je 123456789") is False


# --------------------------------------------------------------------------- #
# Building block for check #1 (db roundtrip asserts level == xp_to_level(xp)).
# --------------------------------------------------------------------------- #


def test_db_roundtrip_expected_level_for_250_xp():
    # 250 xp -> floor(sqrt(250/50)) = floor(sqrt(5)) = 2
    assert xp_to_level(250) == 2


# --------------------------------------------------------------------------- #
# Building block for check #9 (groq budget read uses conservative cost math).
# --------------------------------------------------------------------------- #


def test_groq_cost_is_non_negative_and_zero_for_no_tokens():
    assert estimate_cost("llama-3.1-8b-instant", 0, 0) == 0.0
    assert estimate_cost("llama-3.1-8b-instant", 1000, 1000) > 0.0
