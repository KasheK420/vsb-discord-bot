"""
Unit tests for bot.services.message_index_service.

The index is what makes the honeypot's "delete everything this user posted in
the last 30 minutes" possible: Discord has no API for "messages by user X since
T", only per-channel history, so the bot remembers message ids as it sees them.

Everything here is time-injected (no sleeping, no wall clock) so the TTL and
pruning behaviour can be asserted exactly.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_message_index.py -v
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.message_index_service import RecentMessageIndex  # noqa: E402


def test_records_and_returns_user_messages():
    idx = RecentMessageIndex(ttl_seconds=1800)
    idx.record(user_id=1, channel_id=10, message_id=100, now=1000.0)
    idx.record(user_id=1, channel_id=11, message_id=101, now=1001.0)
    idx.record(user_id=2, channel_id=10, message_id=102, now=1002.0)

    got = idx.recent_for_user(1, window_seconds=1800, now=1003.0)
    assert sorted(got) == [(10, 100), (11, 101)]


def test_other_users_are_not_returned():
    idx = RecentMessageIndex(ttl_seconds=1800)
    idx.record(user_id=1, channel_id=10, message_id=100, now=1000.0)
    assert idx.recent_for_user(999, window_seconds=1800, now=1000.0) == []


def test_entries_outside_the_window_are_excluded():
    idx = RecentMessageIndex(ttl_seconds=1800)
    idx.record(user_id=1, channel_id=10, message_id=100, now=0.0)  # old
    idx.record(user_id=1, channel_id=10, message_id=200, now=1700.0)  # recent

    got = idx.recent_for_user(1, window_seconds=1800, now=1800.0)
    assert got == [(10, 200)]


def test_window_is_clamped_to_ttl():
    """Asking for a longer window than the TTL cannot invent data we dropped."""
    idx = RecentMessageIndex(ttl_seconds=600)
    idx.record(user_id=1, channel_id=10, message_id=100, now=0.0)
    # 1800s window, but TTL is 600 -> the 0.0 entry is already expired at t=700
    assert idx.recent_for_user(1, window_seconds=1800, now=700.0) == []


def test_prune_drops_expired_entries():
    idx = RecentMessageIndex(ttl_seconds=100)
    for i in range(5):
        idx.record(user_id=1, channel_id=10, message_id=i, now=float(i))
    assert idx.size() == 5

    # At t=102.5 the entries from t=0,1,2 are older than the 100s TTL; t=3 and
    # t=4 are not. Deliberately off the boundary — see the test below for that.
    idx.prune(now=102.5)
    assert idx.size() == 2
    assert idx.recent_for_user(1, window_seconds=100, now=102.5) == [(10, 3), (10, 4)]


def test_age_exactly_equal_to_ttl_counts_as_expired():
    """
    Pins the boundary: an entry whose age is exactly the TTL is gone.

    "Lives for N seconds" reads as expiring at N, and prune() and
    recent_for_user() must agree — otherwise a purge could try to delete an id
    that prune already dropped, or skip one it kept.
    """
    idx = RecentMessageIndex(ttl_seconds=100)
    idx.record(user_id=1, channel_id=10, message_id=1, now=0.0)

    assert idx.recent_for_user(1, window_seconds=100, now=100.0) == []
    idx.prune(now=100.0)
    assert idx.size() == 0


def test_prune_removes_emptied_users_entirely():
    idx = RecentMessageIndex(ttl_seconds=10)
    idx.record(user_id=1, channel_id=10, message_id=1, now=0.0)
    idx.prune(now=100.0)
    assert idx.size() == 0
    assert idx.user_count() == 0


def test_forget_user_clears_only_that_user():
    idx = RecentMessageIndex(ttl_seconds=1800)
    idx.record(user_id=1, channel_id=10, message_id=1, now=0.0)
    idx.record(user_id=2, channel_id=10, message_id=2, now=0.0)

    idx.forget_user(1)
    assert idx.recent_for_user(1, window_seconds=1800, now=1.0) == []
    assert idx.recent_for_user(2, window_seconds=1800, now=1.0) == [(10, 2)]


def test_per_user_cap_keeps_the_newest():
    """A spamming account must not be able to blow up memory."""
    idx = RecentMessageIndex(ttl_seconds=1800, max_per_user=3)
    for i in range(10):
        idx.record(user_id=1, channel_id=10, message_id=i, now=float(i))

    got = idx.recent_for_user(1, window_seconds=1800, now=10.0)
    assert [m for _, m in got] == [7, 8, 9]


def test_duplicate_message_id_is_recorded_once():
    idx = RecentMessageIndex(ttl_seconds=1800)
    idx.record(user_id=1, channel_id=10, message_id=100, now=1.0)
    idx.record(user_id=1, channel_id=10, message_id=100, now=2.0)
    assert idx.recent_for_user(1, window_seconds=1800, now=3.0) == [(10, 100)]


def test_group_by_channel_batches_for_bulk_delete():
    """Bulk delete is per-channel, so the caller needs them grouped."""
    idx = RecentMessageIndex(ttl_seconds=1800)
    idx.record(user_id=1, channel_id=10, message_id=1, now=1.0)
    idx.record(user_id=1, channel_id=10, message_id=2, now=2.0)
    idx.record(user_id=1, channel_id=20, message_id=3, now=3.0)

    grouped = idx.recent_for_user_by_channel(1, window_seconds=1800, now=4.0)
    assert grouped == {10: [1, 2], 20: [3]}


def test_stats_reports_size_and_users():
    idx = RecentMessageIndex(ttl_seconds=1800)
    idx.record(user_id=1, channel_id=10, message_id=1, now=1.0)
    idx.record(user_id=2, channel_id=10, message_id=2, now=1.0)
    s = idx.stats()
    assert s["messages"] == 2
    assert s["users"] == 2
    assert s["ttl_seconds"] == 1800
