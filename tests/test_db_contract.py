"""
Unit tests for the bot <-> web database contract
(docs/2026-07-28-db-kontrakt-web.md).

Everything here is Discord-free and DB-free: only the pure decision logic that
guards the four shared tables is covered —

  * bot_logs           — level mapping, duplicate collapsing, buffer drop,
                         self-log loop protection, DELETE-status parsing
  * moderation_queue    — severity mapping, 48 h expiry predicate, decision
                         validation
  * bot_config          — key whitelist (defaults) and the defaults+overlay merge
  * user_warning_state  — the decay rule applied to restored counters

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_db_contract.py -v
"""

import asyncio
import logging
import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

from bot.database.queries.bot_config_queries import BotConfigQueries  # noqa: E402
from bot.database.queries.bot_logs_queries import parse_delete_count  # noqa: E402
from bot.database.queries.moderation_queue_queries import (  # noqa: E402
    ModerationQueueQueries,
    is_stale_pending,
    normalize_severity,
    severity_from_score,
)
from bot.services.bot_config_service import (  # noqa: E402
    BotConfigService,
    build_effective,
    deep_merge,
    filter_overlay,
)
from bot.services.bot_log_sink import (  # noqa: E402
    COLLAPSE_WINDOW_S,
    DBLogHandler,
    level_name,
)
from bot.services.smart_moderation_service import SmartModerationService  # noqa: E402

# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _record(msg: str, *, level: int = logging.INFO, name: str = "bot.test") -> logging.LogRecord:
    return logging.LogRecord(
        name=name, level=level, pathname=__file__, lineno=1, msg=msg, args=(), exc_info=None
    )


# --------------------------------------------------------------------------- #
# 1. bot_logs
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "levelno,expected",
    [
        (logging.DEBUG, "DEBUG"),
        (logging.INFO, "INFO"),
        (logging.WARNING, "WARNING"),
        (logging.ERROR, "ERROR"),
        (logging.CRITICAL, "CRITICAL"),
        (5, "DEBUG"),  # below DEBUG
        (60, "CRITICAL"),  # above CRITICAL
        (25, "INFO"),  # custom level between INFO and WARNING
    ],
)
def test_level_name_always_maps_into_the_check_constraint(levelno, expected):
    assert level_name(levelno) == expected


def test_identical_consecutive_records_collapse_into_repeat_count():
    h = DBLogHandler(level=logging.DEBUG)
    for _ in range(5):
        h.emit(_record("same line"))

    entries, carry, _ = h.take()
    assert len(entries) == 1
    assert entries[0].repeat_count == 5
    assert carry == 0
    assert h.collapsed == 4


def test_different_messages_do_not_collapse():
    h = DBLogHandler(level=logging.DEBUG)
    h.emit(_record("a"))
    h.emit(_record("b"))
    h.emit(_record("a"))

    entries, _, _ = h.take()
    assert [e.message for e in entries] == ["a", "b", "a"]
    assert all(e.repeat_count == 1 for e in entries)


def test_same_message_different_level_does_not_collapse():
    h = DBLogHandler(level=logging.DEBUG)
    h.emit(_record("boom", level=logging.INFO))
    h.emit(_record("boom", level=logging.ERROR))

    entries, _, _ = h.take()
    assert [e.level for e in entries] == ["INFO", "ERROR"]


def test_same_message_different_source_does_not_collapse():
    h = DBLogHandler(level=logging.DEBUG)
    h.emit(_record("x", name="bot.cogs.a"))
    h.emit(_record("x", name="bot.cogs.b"))

    entries, _, _ = h.take()
    assert [e.source for e in entries] == ["bot.cogs.a", "bot.cogs.b"]


def test_collapse_window_expires_after_60s():
    h = DBLogHandler(level=logging.DEBUG)
    h.emit(_record("same line"))
    # Age the buffered entry past the collapse window.
    h._buffer[-1].first_ts -= COLLAPSE_WINDOW_S + 1
    h.emit(_record("same line"))

    entries, _, _ = h.take()
    assert len(entries) == 2


def test_repeats_after_a_flush_fold_into_the_last_written_row():
    h = DBLogHandler(level=logging.DEBUG)
    h.emit(_record("repeated"))
    entries, carry, _ = h.take()
    assert carry == 0
    h.note_written(entries, last_row_id=42)

    h.emit(_record("repeated"))
    h.emit(_record("repeated"))

    entries2, carry2, row_id = h.take()
    assert entries2 == []
    assert carry2 == 2
    assert row_id == 42


def test_carry_is_not_used_when_the_previous_batch_was_dropped():
    h = DBLogHandler(level=logging.DEBUG)
    h.emit(_record("repeated"))
    entries, _, _ = h.take()
    h.note_dropped(entries)  # DB was down

    h.emit(_record("repeated"))
    entries2, carry2, row_id = h.take()
    assert carry2 == 0
    assert row_id is None
    assert len(entries2) == 1


def test_handler_ignores_its_own_modules_to_prevent_a_log_loop():
    h = DBLogHandler(level=logging.DEBUG)
    h.emit(_record("sink failed", level=logging.ERROR, name="bot.services.bot_log_sink"))
    h.emit(_record("query failed", name="bot.database.queries.bot_logs_queries"))
    h.emit(_record("nested", name="bot.services.bot_log_sink.sub"))

    entries, carry, _ = h.take()
    assert entries == []
    assert carry == 0


def test_records_marked_no_db_are_skipped():
    h = DBLogHandler(level=logging.DEBUG)
    rec = _record("secret")
    rec.no_db = True
    h.emit(rec)
    assert h.take()[0] == []


def test_buffer_is_bounded_and_drops_the_oldest_rows():
    h = DBLogHandler(level=logging.DEBUG, max_buffer=10)
    for i in range(25):
        h.emit(_record(f"line {i}"))

    entries, _, _ = h.take()
    assert len(entries) == 10
    # Newest survive, oldest were dropped.
    assert entries[-1].message == "line 24"
    assert h.dropped == 15


def test_emit_never_raises_even_on_a_broken_record():
    h = DBLogHandler(level=logging.DEBUG)

    class Exploding:
        def __str__(self):
            raise RuntimeError("boom")

    rec = logging.LogRecord("bot.test", logging.INFO, __file__, 1, Exploding(), (), None)
    h.emit(rec)  # must not raise
    # Whatever happened, nothing escaped and the handler is still usable.
    h.emit(_record("still working"))
    assert any(e.message == "still working" for e in h.take()[0])


def test_should_flush_respects_batch_size_and_age():
    h = DBLogHandler(level=logging.DEBUG)
    assert h.should_flush() is False
    h.emit(_record("one"))
    assert h.should_flush() is False  # young and small
    h._buffer[0].first_ts -= 5  # older than the 2 s flush interval
    assert h.should_flush() is True

    h2 = DBLogHandler(level=logging.DEBUG)
    for i in range(60):
        h2.emit(_record(f"m{i}"))
    assert h2.should_flush() is True


@pytest.mark.parametrize(
    "status,expected",
    [("DELETE 42", 42), ("DELETE 0", 0), (None, 0), ("", 0), ("DELETE", 0), ("garbage", 0)],
)
def test_parse_delete_count(status, expected):
    assert parse_delete_count(status) == expected


# --------------------------------------------------------------------------- #
# 2. moderation_queue
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "value,expected",
    [
        ("low", "low"),
        ("HIGH", "high"),
        (" medium ", "medium"),
        ("bogus", "medium"),
        (None, "medium"),
        ("", "medium"),
    ],
)
def test_normalize_severity_never_violates_the_check_constraint(value, expected):
    assert normalize_severity(value) == expected


@pytest.mark.parametrize(
    "score,violations,expected",
    [
        (0, [], "low"),
        (5, ["excessive_caps"], "low"),
        (12, ["invite_link"], "medium"),
        (39, ["suspicious_link"], "medium"),
        (40, ["spam"], "high"),
        (1, ["hate_detected"], "high"),  # hate is always high, whatever the score
        ("nonsense", [], "low"),
    ],
)
def test_severity_from_score(score, violations, expected):
    assert severity_from_score(score, violations) == expected


def test_pending_expiry_predicate_is_48h():
    now = datetime(2026, 7, 28, 12, 0, tzinfo=UTC)
    assert is_stale_pending(now - timedelta(hours=49), now) is True
    assert is_stale_pending(now - timedelta(hours=47), now) is False
    assert is_stale_pending(now - timedelta(hours=48, seconds=1), now) is True
    # Unknown timestamps are never treated as expired (fail safe).
    assert is_stale_pending(None, now) is False
    assert is_stale_pending(now, None) is False
    assert is_stale_pending("not a date", now) is False


@pytest.mark.asyncio
async def test_decide_rejects_an_invalid_status():
    with pytest.raises(ValueError):
        await ModerationQueueQueries.decide(None, 1, status="expired", decided_by=1)
    with pytest.raises(ValueError):
        await ModerationQueueQueries.decide(
            None, 1, status="approved", decided_by=1, decided_source="cron"
        )


@pytest.mark.asyncio
async def test_queue_queries_are_no_ops_without_a_pool():
    assert await ModerationQueueQueries.ensure_schema(None) is None
    assert await ModerationQueueQueries.load_pending(None) == []
    assert await ModerationQueueQueries.fetch_executable(None) == []
    assert await ModerationQueueQueries.expire_stale_pending(None) == 0
    assert await ModerationQueueQueries.counts(None) == {}
    assert (
        await ModerationQueueQueries.enqueue(
            None, message_id=1, channel_id=2, user_id=3, content="c", reason="r"
        )
        is None
    )


# --------------------------------------------------------------------------- #
# 3. bot_config
# --------------------------------------------------------------------------- #


def test_deep_merge_keeps_untouched_nested_keys():
    base = {"limits": {"a": 1, "b": 2}, "enabled": True}
    out = deep_merge(base, {"limits": {"b": 99}})
    assert out == {"limits": {"a": 1, "b": 99}, "enabled": True}
    # The base must not be mutated (it is the rollback target).
    assert base == {"limits": {"a": 1, "b": 2}, "enabled": True}


def test_deep_merge_replaces_lists_wholesale():
    out = deep_merge({"whitelisted_channels": [1, 2, 3]}, {"whitelisted_channels": [9]})
    assert out["whitelisted_channels"] == [9]


def test_whitelist_rejects_unknown_keys():
    defaults = {"enabled": True, "limits": {}}
    accepted, rejected = filter_overlay({"enabled": False, "rm_rf": "/"}, defaults)
    assert accepted == {"enabled": False}
    assert rejected == ["rm_rf"]


def test_whitelist_rejects_the_reserved_effective_prefix():
    defaults = {"enabled": True}
    accepted, rejected = filter_overlay(
        {"effective.enabled": False, "effective._meta": {}}, defaults
    )
    assert accepted == {}
    assert sorted(rejected) == ["effective._meta", "effective.enabled"]


def test_build_effective_applies_only_known_keys():
    defaults = {"enabled": True, "limits": {"daily_ai_limit": 500, "max_lines_per_message": 12}}
    effective, rejected = build_effective(
        defaults, {"limits": {"daily_ai_limit": 100}, "nope": 1, "effective.x": 2}
    )
    assert effective["limits"] == {"daily_ai_limit": 100, "max_lines_per_message": 12}
    assert effective["enabled"] is True
    assert sorted(rejected) == ["effective.x", "nope"]


def test_empty_overlay_is_exactly_the_defaults():
    defaults = {"enabled": True, "limits": {"x": 1}}
    effective, rejected = build_effective(defaults, {})
    assert effective == defaults
    assert rejected == []


def _bare_config_service(defaults):
    """BotConfigService without a pool (no DB is touched in these tests)."""
    return BotConfigService(lambda: None, defaults)


def test_register_defaults_whitelists_a_cog_owned_section():
    svc = _bare_config_service({"enabled": True})
    svc.register_defaults("economy", {"message": {"xp": 5}})
    effective, rejected = build_effective(svc.defaults, {"economy": {"message": {"xp": 9}}})
    assert rejected == []
    assert effective["economy"]["message"]["xp"] == 9
    assert effective["enabled"] is True


def test_register_defaults_deep_merges_instead_of_truncating_the_section():
    svc = _bare_config_service({})
    svc.register_defaults("economy", {"message": {"xp": 5, "points": 1}, "daily_cap_xp": 500})
    effective, _ = build_effective(svc.defaults, {"economy": {"message": {"xp": 9}}})
    # The web sent one nested key; everything else must survive.
    assert effective["economy"] == {"message": {"xp": 9, "points": 1}, "daily_cap_xp": 500}


def test_register_defaults_stores_a_copy_not_a_reference():
    values = {"message": {"xp": 5}}
    svc = _bare_config_service({})
    svc.register_defaults("economy", values)
    values["message"]["xp"] = 999
    assert svc.defaults["economy"]["message"]["xp"] == 5


@pytest.mark.parametrize("bad", ["", None, 123, "effective.economy"])
def test_register_defaults_refuses_a_bad_section_name(bad):
    svc = _bare_config_service({})
    with pytest.raises(ValueError):
        svc.register_defaults(bad, {})


def test_set_base_defaults_keeps_registered_sections_alive():
    """/modreload replaces the moderation.json defaults — a cog's section must
    not silently disappear with it."""
    svc = _bare_config_service({"enabled": True, "version": "1.0"})
    svc.register_defaults("economy", {"daily_cap_xp": 500})
    svc.set_base_defaults({"enabled": False, "version": "2.0"})
    assert svc.defaults["version"] == "2.0"
    assert svc.defaults["economy"] == {"daily_cap_xp": 500}


def test_section_returns_an_empty_dict_for_unknown_or_scalar_keys():
    svc = _bare_config_service({"enabled": True})
    assert svc.section("economy") == {}
    assert svc.section("enabled") == {}
    svc.register_defaults("economy", {"daily_cap_xp": 500})
    assert svc.section("economy") == {"daily_cap_xp": 500}


def test_patch_section_merges_into_the_overlay_row_not_over_it(monkeypatch):
    """Slash příkaz i web píšou do stejného řádku — jeden nesmí smazat druhého."""
    stored = {"messages": {"welcome": {"enabled": True}, "autorole": {"role_ids": [1]}}}
    written = {}

    async def fake_overlay(pool):
        return stored

    async def fake_upsert(pool, key, value, *, updated_by="bot"):
        written["key"] = key
        written["value"] = value
        written["by"] = updated_by

    monkeypatch.setattr(BotConfigQueries, "get_overlay", fake_overlay)
    monkeypatch.setattr(BotConfigQueries, "upsert", fake_upsert)

    svc = _bare_config_service({})
    svc.register_defaults("messages", {"welcome": {}, "autorole": {}})
    ok = asyncio.run(
        svc.patch_section("messages", {"autorole": {"role_ids": [1, 2]}}, updated_by="discord:7")
    )
    assert ok is True
    assert written["key"] == "messages"
    assert written["by"] == "discord:7"
    # Sourozenecké klíče přežily; změnil se jen ten poslaný.
    assert written["value"]["welcome"] == {"enabled": True}
    assert written["value"]["autorole"]["role_ids"] == [1, 2]


def test_patch_section_refuses_nonsense_and_survives_a_dead_database(monkeypatch):
    svc = _bare_config_service({})
    assert asyncio.run(svc.patch_section("", {"a": 1})) is False
    assert asyncio.run(svc.patch_section("effective.x", {"a": 1})) is False
    assert asyncio.run(svc.patch_section("messages", {})) is False

    async def boom(pool):
        raise RuntimeError("db down")

    monkeypatch.setattr(BotConfigQueries, "get_overlay", boom)
    # Výpadek databáze nesmí shodit slash příkaz, natož bota.
    assert asyncio.run(svc.patch_section("messages", {"autorole": {}})) is False


def test_apply_effective_config_refuses_an_empty_config():
    svc = SmartModerationService()
    before = svc.config
    with pytest.raises(ValueError):
        svc.apply_effective_config({})
    assert svc.config is before


def test_apply_effective_config_swaps_config_and_recompiles():
    svc = SmartModerationService()
    svc.apply_effective_config(
        {"version": "test-1", "enabled": True, "bad_words": {"demo": [r"\bfoo\b"]}}
    )
    assert svc.config["version"] == "test-1"
    assert "bad_words_demo" in svc.compiled_regex
    assert svc._matches_any_bad_word("this is foo here") is True


# --------------------------------------------------------------------------- #
# 4. user_warning_state
# --------------------------------------------------------------------------- #


def test_warning_count_combines_memory_and_restored_state():
    svc = SmartModerationService()
    svc.user_warnings["1"] = [{"timestamp": datetime.now(UTC)}]
    svc._persisted_warn["1"] = 3
    assert svc.warning_count("1") == 4
    assert svc.warning_count(1) == 4  # int and str keys agree
    assert svc.warning_count("999") == 0


def test_restored_counters_decay_with_the_existing_retention_rule():
    svc = SmartModerationService()
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=90)
    svc._persisted_warn = {"fresh": 2, "stale": 5, "unknown": 1}
    svc._persisted_warn_last_at = {"fresh": now, "stale": now - timedelta(days=120)}
    svc._warn_state_loaded = {"fresh", "stale", "unknown"}

    removed = svc._decay_persisted_warnings(cutoff)

    assert removed == 2
    assert svc._persisted_warn == {"fresh": 2}
    # Forgotten users are re-read from the DB the next time they appear.
    assert svc._warn_state_loaded == {"fresh"}


def test_decay_is_a_no_op_when_everything_is_fresh():
    svc = SmartModerationService()
    now = datetime.now(UTC)
    svc._persisted_warn = {"a": 1}
    svc._persisted_warn_last_at = {"a": now}
    assert svc._decay_persisted_warnings(now - timedelta(days=90)) == 0
    assert svc._persisted_warn == {"a": 1}
