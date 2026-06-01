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
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.auth_service import (  # noqa: E402
    CAS_STATE_TTL_MINUTES,
    USER_TYPE_STUDENT,
    USER_TYPE_TEACHER,
    classify_user_type,
    hash_state,
    is_state_expired,
    state_is_usable,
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
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=timezone.utc)
    created = now - timedelta(minutes=5)
    assert is_state_expired(created, now=now) is False


def test_state_expired_after_ttl():
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=timezone.utc)
    created = now - timedelta(minutes=CAS_STATE_TTL_MINUTES, seconds=1)
    assert is_state_expired(created, now=now) is True


def test_state_expired_exactly_at_ttl_boundary():
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=timezone.utc)
    created = now - timedelta(minutes=CAS_STATE_TTL_MINUTES)
    # boundary is inclusive (>=) => expired
    assert is_state_expired(created, now=now) is True


def test_is_state_expired_treats_naive_as_utc():
    # legacy in-memory records stored datetime.utcnow() (naive)
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=timezone.utc)
    created_naive = datetime(2026, 5, 31, 11, 59, 0)  # 1 min ago, naive
    assert is_state_expired(created_naive, now=now) is False


def test_is_state_expired_custom_ttl():
    now = datetime(2026, 5, 31, 12, 0, 0, tzinfo=timezone.utc)
    created = now - timedelta(minutes=3)
    assert is_state_expired(created, now=now, ttl_minutes=2) is True
    assert is_state_expired(created, now=now, ttl_minutes=10) is False


# --------------------------------------------------------------------------- #
# state_is_usable (single-use + TTL gate)
# --------------------------------------------------------------------------- #

def _fresh_record(**over):
    rec = {
        "discord_user_id": "123",
        "timestamp": datetime.now(timezone.utc),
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
    old = datetime.now(timezone.utc) - timedelta(minutes=CAS_STATE_TTL_MINUTES + 1)
    assert state_is_usable(_fresh_record(timestamp=old)) is False


def test_unusable_when_no_timestamp():
    rec = {"discord_user_id": "123", "used": False}
    assert state_is_usable(rec) is False


def test_usable_accepts_created_at_key():
    # DB-shaped records use 'created_at' if 'timestamp' is missing
    rec = {"discord_user_id": "123", "used": False,
           "created_at": datetime.now(timezone.utc)}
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


@pytest.mark.parametrize("affiliation", ["employee", "faculty", "staff", "teacher",
                                          "EMPLOYEE", "Faculty"])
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
