"""
Unit testy pro čisté (Discord/DB-free) stavební bloky diagnostických cogů:

  * status_icon / format_component_line / build_selftest_report
    — skládání self-test reportu z dílčích bool výsledků,
  * summarize_moderation — sloučení rule + AI verdiktu (náhled, žádná akce),
  * server_log helpers — redact_links, account_age_days, diff_roles, truncate.

Spuštění z kořene repa:
    .venv/Scripts/python.exe -m pytest tests/test_diagnostics.py -v
"""

import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import discord  # noqa: E402
from discord import app_commands  # noqa: E402

from bot.cogs.diagnostics_cog import (  # noqa: E402
    REQUIRED_COGS,
    SELFTEST_COMPONENTS,
    DiagnosticsCog,
    build_selftest_report,
    evaluate_required_cogs,
    format_component_line,
    status_icon,
    summarize_moderation,
)
from bot.cogs.server_log_cog import (  # noqa: E402
    account_age_days,
    diff_roles,
    redact_links,
    truncate,
)


# --------------------------------------------------------------------------- #
# status_icon
# --------------------------------------------------------------------------- #


def test_status_icon():
    assert status_icon(True) == "✅"
    assert status_icon(False) == "❌"
    assert status_icon(None) == "⚠️"


# --------------------------------------------------------------------------- #
# format_component_line
# --------------------------------------------------------------------------- #


def test_format_component_line_known_label():
    line = format_component_line("database", True, "SELECT 1 → 1")
    assert line.startswith("✅")
    assert "Databáze" in line
    assert "SELECT 1 → 1" in line


def test_format_component_line_unknown_key_falls_back_to_key():
    line = format_component_line("custom_thing", False)
    assert line.startswith("❌")
    assert "custom_thing" in line


# --------------------------------------------------------------------------- #
# build_selftest_report
# --------------------------------------------------------------------------- #


def test_build_report_all_ok():
    results = {k: (True, "ok") for k in SELFTEST_COMPONENTS}
    text, all_ok = build_selftest_report(results)
    assert all_ok is True
    # všechny komponenty jsou na výstupu
    assert text.count("✅") == len(SELFTEST_COMPONENTS)
    assert "❌" not in text


def test_build_report_failure_flips_all_ok():
    results = {
        "database": (True, "ok"),
        "ai_service": (False, "chybí klíč"),
        "moderation": (True, "ok"),
    }
    text, all_ok = build_selftest_report(results)
    assert all_ok is False
    assert "❌" in text


def test_build_report_none_is_not_failure():
    results = {
        "database": (True, "ok"),
        "webserver": (None, "neběží"),
    }
    text, all_ok = build_selftest_report(results)
    assert all_ok is True  # None se nepočítá jako selhání
    assert "⚠️" in text


def test_build_report_respects_fixed_order():
    # zamíchaný vstup -> výstup v pořadí SELFTEST_COMPONENTS
    results = {
        "slash_commands": (True, ""),
        "database": (True, ""),
        "cogs": (True, ""),
    }
    text, _ = build_selftest_report(results)
    lines = text.splitlines()
    # database musí být před cogs a slash_commands
    idx_db = next(i for i, l in enumerate(lines) if "Databáze" in l)
    idx_cogs = next(i for i, l in enumerate(lines) if "cogy" in l.lower())
    idx_slash = next(i for i, l in enumerate(lines) if "Slash" in l)
    assert idx_db < idx_cogs < idx_slash


def test_build_report_includes_extra_keys_after_known():
    results = {
        "database": (True, ""),
        "extra_check": (True, "navíc"),
    }
    text, _ = build_selftest_report(results)
    assert "extra_check" in text


# --------------------------------------------------------------------------- #
# summarize_moderation
# --------------------------------------------------------------------------- #


def test_summarize_clean_text_no_action():
    s = summarize_moderation(
        suspicion_score=0,
        violations=[],
        ai_result={"is_appropriate": True, "confidence": 0.1, "severity": "low"},
        dry_run=True,
        ai_threshold=0.85,
    )
    assert s["would_act"] is False
    assert s["action"] == "žádná akce"
    assert s["categories"] == []


def test_summarize_rule_hit_triggers_warning():
    s = summarize_moderation(
        suspicion_score=10,
        violations=["toxic_detected"],
        ai_result=None,
        dry_run=True,
        ai_threshold=0.85,
    )
    assert s["would_act"] is True
    assert "toxic_detected" in s["categories"]
    assert s["rule_score"] == 10


def test_summarize_ai_high_confidence_high_severity_is_ban():
    s = summarize_moderation(
        suspicion_score=0,
        violations=[],
        ai_result={
            "is_appropriate": False,
            "confidence": 0.95,
            "severity": "critical",
            "categories": ["hate"],
        },
        dry_run=False,
        ai_threshold=0.85,
    )
    assert s["would_act"] is True
    assert "ban" in s["action"]
    assert "hate" in s["categories"]
    assert s["dry_run"] is False


def test_summarize_ai_below_threshold_does_not_act_on_ai_alone():
    s = summarize_moderation(
        suspicion_score=0,
        violations=[],
        ai_result={"is_appropriate": False, "confidence": 0.50, "severity": "high"},
        dry_run=True,
        ai_threshold=0.85,
    )
    # AI pod prahem a žádný rule hit -> žádná akce
    assert s["would_act"] is False
    assert s["action"] == "žádná akce"


def test_summarize_merges_rule_and_ai_categories():
    s = summarize_moderation(
        suspicion_score=10,
        violations=["toxic_detected"],
        ai_result={
            "is_appropriate": False,
            "confidence": 0.9,
            "severity": "medium",
            "violations": ["spam"],
        },
        dry_run=True,
        ai_threshold=0.85,
    )
    assert "toxic_detected" in s["categories"]
    assert "spam" in s["categories"]


def test_summarize_non_numeric_confidence_is_safe_zero():
    # AI vrátí nečíselnou confidence -> nesmí spadnout, bere se 0.0
    s = summarize_moderation(
        suspicion_score=0,
        violations=[],
        ai_result={"is_appropriate": False, "confidence": "n/a", "severity": "high"},
        dry_run=True,
        ai_threshold=0.85,
    )
    assert s["confidence"] == 0.0
    assert s["would_act"] is False  # pod prahem (0.0) a žádný rule hit


def test_summarize_none_confidence_is_safe_zero():
    s = summarize_moderation(
        suspicion_score=0,
        violations=[],
        ai_result={"is_appropriate": False, "confidence": None, "severity": "high"},
        dry_run=True,
        ai_threshold=0.85,
    )
    assert s["confidence"] == 0.0


# --------------------------------------------------------------------------- #
# evaluate_required_cogs
# --------------------------------------------------------------------------- #


def test_evaluate_required_cogs_all_present():
    ok, detail = evaluate_required_cogs(REQUIRED_COGS)
    assert ok is True
    assert "vše přítomno" in detail


def test_evaluate_required_cogs_reports_missing():
    ok, detail = evaluate_required_cogs(["AdminCog", "AICog"])
    assert ok is False
    assert "HealthCog" in detail
    assert "DiagnosticsCog" in detail


def test_evaluate_required_cogs_ignores_extra_loaded():
    loaded = REQUIRED_COGS + ["EconomyCog", "TicketCog"]
    ok, _ = evaluate_required_cogs(loaded)
    assert ok is True


def test_evaluate_required_cogs_custom_required_list():
    ok, detail = evaluate_required_cogs(["FooCog"], required=["FooCog", "BarCog"])
    assert ok is False
    assert "BarCog" in detail


def test_evaluate_required_cogs_accepts_set():
    ok, _ = evaluate_required_cogs(set(REQUIRED_COGS))
    assert ok is True


def test_key_cogs_in_selftest_components():
    assert "key_cogs" in SELFTEST_COMPONENTS


# --------------------------------------------------------------------------- #
# /diag skupina — registrační politika (class-level group, staff-only)
# --------------------------------------------------------------------------- #


def test_diag_is_class_level_group():
    # Skupina musí být class-level (sdílená přes třídu), ne instanční.
    assert isinstance(DiagnosticsCog.diag, app_commands.Group)
    assert DiagnosticsCog.diag.name == "diag"


def test_diag_group_is_guild_only_and_staff_gated():
    grp = DiagnosticsCog.diag
    assert grp.guild_only is True
    # default_permissions = Manage Server (staff/tester gate na úrovni Discordu)
    assert grp.default_permissions is not None
    assert grp.default_permissions.manage_guild is True


def test_diag_group_has_all_slash_subcommands():
    names = {c.name for c in DiagnosticsCog.diag.commands}
    assert names == {"selftest", "modtest", "authtest", "aitest", "functest"}


def test_diagnostics_cog_no_flat_app_commands():
    # Po refactoru nesmí na cogu zůstat ploché (top-level) @app_commands.command —
    # všechny slash příkazy patří pod skupinu /diag (mají parent == diag).
    flat = [
        m
        for m in vars(DiagnosticsCog).values()
        if isinstance(m, app_commands.Command) and m.parent is None
    ]
    assert flat == []
    # a všechny Command objekty v namespace mají jako parent skupinu diag
    in_group = [
        m for m in vars(DiagnosticsCog).values() if isinstance(m, app_commands.Command)
    ]
    assert in_group, "očekávané slash subkomandy v namespace"
    assert all(m.parent is DiagnosticsCog.diag for m in in_group)


def test_diagnostics_cog_keeps_prefix_commands():
    # Prefix `!` varianty zůstávají pro pohodlí.
    cmd_names = {c.name for c in DiagnosticsCog.__cog_commands__}
    for expected in ("selftest", "modtest", "authtest", "aitest", "functest"):
        assert expected in cmd_names


# --------------------------------------------------------------------------- #
# server_log helpers
# --------------------------------------------------------------------------- #


def test_redact_links_wraps_urls_in_code():
    out = redact_links("koukni na https://evil.example/x a discord.gg/abc")
    assert "`https://evil.example/x`" in out
    assert "`discord.gg/abc`" in out


def test_redact_links_empty():
    assert redact_links("") == ""
    assert redact_links(None) == ""


def test_redact_links_plain_text_untouched():
    assert redact_links("jen text bez odkazu") == "jen text bez odkazu"


def test_truncate_short_passthrough():
    assert truncate("ahoj", 1024) == "ahoj"


def test_truncate_long_gets_ellipsis():
    out = truncate("x" * 2000, 1024)
    assert len(out) == 1024
    assert out.endswith("…")


def test_truncate_none():
    assert truncate(None) == "—"


def test_account_age_days():
    now = datetime(2026, 1, 11, tzinfo=timezone.utc)
    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert account_age_days(created, now) == 10


def test_account_age_days_naive_input_treated_as_utc():
    now = datetime(2026, 1, 11, tzinfo=timezone.utc)
    created = datetime(2026, 1, 4)  # naive
    assert account_age_days(created, now) == 7


def test_account_age_days_future_is_clamped_to_zero():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    created = now + timedelta(days=5)
    assert account_age_days(created, now) == 0


def test_diff_roles():
    added, removed = diff_roles([1, 2, 3], [2, 3, 4, 5])
    assert added == [4, 5]
    assert removed == [1]


def test_diff_roles_no_change():
    added, removed = diff_roles([1, 2], [2, 1])
    assert added == []
    assert removed == []
