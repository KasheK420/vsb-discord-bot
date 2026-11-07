"""
Unit tests for the pure (Discord/DB-free) building blocks of the CAS auth
hardening (W1 robustness):

  * hash_state          — deterministic sha256(state:discord_id:secret), the
                          single-use-friendly hash persisted in cas_auth_state.
  * is_state_expired    — TTL decision, tz-aware/naive tolerant.
  * state_is_usable     — combined exists / not-used / not-expired gate that
                          both the in-memory and DB resolution paths funnel
                          through (single-use enforcement).
  * classify_user_type  — student(0)/teacher(2) from eduPersonAffiliation/groups.

These never touch Discord or the database, so they run without fixtures.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_auth.py -v
"""

import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.auth_service import (
    CAS_STATE_TTL_MINUTES,
    MAX_PENDING_AUTHS,
    MAX_USED_TICKETS,
    USED_TICKET_TTL_S,
    USER_TYPE_STUDENT,
    USER_TYPE_TEACHER,
    classify_user_type,
    hash_state,
    is_state_expired,
    prune_pending_auths,
    state_is_usable,
    trim_used_tickets,
)

# --------------------------------------------------------------------------- #
# hash_state
# --------------------------------------------------------------------------- #


def test_hash_state_is_deterministic():
    a = hash_state("abc123", 286560250578862080, "secret")
    b = hash_state("abc123", 286560250578862080, "secret")
    assert a == b
    assert len(a) == 64  # sha256 hex digest


def test_hash_state_int_and_str_discord_id_match():
    # discord_id may arrive as int (DB BIGINT) or str (in-memory) — must agree
    # because the DB lookup reconstructs the hash from the BIGINT column.
    assert hash_state("s", 123, "k") == hash_state("s", "123", "k")


def test_hash_state_differs_on_state():
    assert hash_state("one", 1, "k") != hash_state("two", 1, "k")


def test_hash_state_differs_on_discord_id():
    assert hash_state("s", 1, "k") != hash_state("s", 2, "k")


def test_hash_state_differs_on_secret():
    assert hash_state("s", 1, "k1") != hash_state("s", 1, "k2")


def test_hash_state_does_not_leak_plaintext():
    secret = "topsecret"
    digest = hash_state("plainstate", 42, secret)
    assert "plainstate" not in digest
    assert secret not in digest


# --------------------------------------------------------------------------- #
# is_state_expired
# --------------------------------------------------------------------------- #


def test_default_ttl_is_15_minutes():
    assert CAS_STATE_TTL_MINUTES == 15


def test_fresh_state_not_expired():
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=UTC)
    created = now - timedelta(minutes=5)
    assert is_state_expired(created, now=now) is False


def test_state_expired_after_ttl():
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=UTC)
    created = now - timedelta(minutes=CAS_STATE_TTL_MINUTES, seconds=1)
    assert is_state_expired(created, now=now) is True


def test_state_expired_exactly_at_ttl_boundary():
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=UTC)
    created = now - timedelta(minutes=CAS_STATE_TTL_MINUTES)
    # boundary is inclusive (>=) => expired
    assert is_state_expired(created, now=now) is True


def test_is_state_expired_treats_naive_as_utc():
    # legacy in-memory records stored datetime.utcnow() (naive)
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=UTC)
    created_naive = datetime(2026, 5, 31, 11, 59, 0)  # 1 min ago, naive
    assert is_state_expired(created_naive, now=now) is False


def test_is_state_expired_custom_ttl():
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=UTC)
    created = now - timedelta(minutes=3)
    assert is_state_expired(created, now=now, ttl_minutes=2) is True
    assert is_state_expired(created, now=now, ttl_minutes=10) is False


# --------------------------------------------------------------------------- #
# state_is_usable (single-use + TTL gate)
# --------------------------------------------------------------------------- #


def _fresh_record(**over):
    rec = {
        "discord_user_id": "123",
        "timestamp": datetime.now(UTC),
        "used": False,
    }
    rec.update(over)
    return rec


def test_usable_fresh_record():
    assert state_is_usable(_fresh_record()) is True


def test_unusable_when_none():
    assert state_is_usable(None) is False


def test_unusable_when_empty():
    assert state_is_usable({}) is False


def test_unusable_when_used():
    assert state_is_usable(_fresh_record(used=True)) is False


def test_unusable_when_expired():
    old = datetime.now(UTC) - timedelta(minutes=CAS_STATE_TTL_MINUTES + 1)
    assert state_is_usable(_fresh_record(timestamp=old)) is False


def test_unusable_when_no_timestamp():
    rec = {"discord_user_id": "123", "used": False}
    assert state_is_usable(rec) is False


def test_usable_accepts_created_at_key():
    # DB-shaped records use 'created_at' if 'timestamp' is missing
    rec = {"discord_user_id": "123", "used": False, "created_at": datetime.now(UTC)}
    assert state_is_usable(rec) is True


def test_single_use_once_marked_used_is_unusable():
    rec = _fresh_record()
    assert state_is_usable(rec) is True
    rec["used"] = True  # simulate consume
    assert state_is_usable(rec) is False


# --------------------------------------------------------------------------- #
# classify_user_type
# --------------------------------------------------------------------------- #


def test_student_by_default():
    assert classify_user_type([], []) == USER_TYPE_STUDENT


def test_student_when_only_student_affiliation():
    assert classify_user_type([], ["student"]) == USER_TYPE_STUDENT


@pytest.mark.parametrize(
    "affiliation", ["employee", "faculty", "staff", "teacher", "EMPLOYEE", "Faculty"]
)
def test_teacher_by_affiliation(affiliation):
    assert classify_user_type([], [affiliation]) == USER_TYPE_TEACHER


@pytest.mark.parametrize("group", ["employees", "staff", "faculty", "teachers"])
def test_teacher_by_group(group):
    assert classify_user_type([group], []) == USER_TYPE_TEACHER


def test_teacher_when_mixed_affiliations():
    assert classify_user_type([], ["student", "employee"]) == USER_TYPE_TEACHER


def test_classify_accepts_comma_string():
    # CAS sometimes hands attributes as a raw comma-joined string
    assert classify_user_type("", "student,employee") == USER_TYPE_TEACHER
    assert classify_user_type("", "student") == USER_TYPE_STUDENT


def test_classify_tolerates_none():
    assert classify_user_type(None, None) == USER_TYPE_STUDENT


def test_classify_substring_match_affiliation():
    # eduPersonAffiliation values like 'employee@vsb.cz' should still match
    assert classify_user_type([], ["employee@vsb.cz"]) == USER_TYPE_TEACHER


def test_user_type_constants():
    assert USER_TYPE_STUDENT == 0
    assert USER_TYPE_TEACHER == 2


# --------------------------------------------------------------------------- #
# trim_used_tickets (anti-replay bookkeeping)
# --------------------------------------------------------------------------- #


def test_trim_noop_under_cap():
    used = {f"ST-{i}": float(i) for i in range(10)}
    assert trim_used_tickets(used, now=1000.0, max_size=100) is used


def test_trim_drops_only_stale_entries():
    now = 10_000.0
    used = {"old": now - USED_TICKET_TTL_S - 1, "fresh": now - 1}
    trimmed = trim_used_tickets(used, now=now, max_size=1)
    assert "fresh" in trimmed
    assert "old" not in trimmed


def test_trim_recent_tickets_survive_unlike_old_set_trim():
    # The old list(set)[-500:] trim could drop ANY ticket. Recent (still
    # replayable) tickets must always survive a trim now.
    now = 5_000.0
    used = {f"stale-{i}": now - 500.0 for i in range(20)}
    used["just-used"] = now
    trimmed = trim_used_tickets(used, now=now, max_size=5)
    assert "just-used" in trimmed


def test_trim_evicts_oldest_first_when_all_fresh():
    now = 1_000.0
    used = {f"ST-{i}": now - i for i in range(10)}  # ST-9 oldest, all in TTL
    trimmed = trim_used_tickets(used, now=now, ttl_s=3600, max_size=4)
    assert len(trimmed) == 4
    assert set(trimmed) == {"ST-0", "ST-1", "ST-2", "ST-3"}  # newest kept


def test_trim_default_constants_sane():
    assert USED_TICKET_TTL_S == 120
    assert MAX_USED_TICKETS == 1000


# --------------------------------------------------------------------------- #
# prune_pending_auths (anti-DoS for the in-memory state dict)
# --------------------------------------------------------------------------- #


def _pending(ts, used=False):
    return {"discord_user_id": "123", "timestamp": ts, "used": used}


def test_prune_drops_expired_and_used():
    now = datetime.now(UTC)
    old = now - timedelta(minutes=CAS_STATE_TTL_MINUTES + 1)
    pending = {
        "expired": _pending(old),
        "used": _pending(now, used=True),
        "fresh": _pending(now),
    }
    prune_pending_auths(pending, now=now)
    assert set(pending) == {"fresh"}


def test_prune_caps_size_oldest_first():
    now = datetime.now(UTC)
    pending = {
        f"s{i}": _pending(now - timedelta(seconds=i)) for i in range(10)
    }  # s9 oldest, all fresh
    prune_pending_auths(pending, now=now, max_size=4)
    assert len(pending) == 4
    assert set(pending) == {"s0", "s1", "s2", "s3"}  # newest kept


def test_prune_noop_when_all_fresh_and_under_cap():
    now = datetime.now(UTC)
    pending = {"a": _pending(now), "b": _pending(now)}
    prune_pending_auths(pending, now=now)
    assert set(pending) == {"a", "b"}


def test_prune_default_cap_constant():
    assert MAX_PENDING_AUTHS == 5000


# ---------------------------------------------------------------------------
# _locale_str — the discord.Locale enum must not reach asyncpg (2026-07-29: the
# failing discord_profiles upsert took down the FK under both verification_audit
# and discord_user_stats; three warnings, one cause).
# ---------------------------------------------------------------------------


def test_locale_str_converts_enum_and_keeps_none():
    import enum

    from bot.services.auth_service import _locale_str

    class _FakeLocale(enum.Enum):
        czech = "cs"

        def __str__(self) -> str:
            return self.value

    assert _locale_str(_FakeLocale.czech) == "cs"
    assert _locale_str("en-US") == "en-US"
    assert _locale_str(None) is None
    assert _locale_str("") is None


def test_discord_locale_enum_itself_converts():
    """discord.Locale itself — if the library changed __str__, this should break here."""
    import discord

    from bot.services.auth_service import _locale_str

    assert _locale_str(discord.Locale.czech) == "cs"
