# bot/services/message_index_service.py
#
# A short-lived, in-memory index of "which message ids did each user post
# recently", used by the honeypot to purge a compromised account's output.
#
# Why this exists
# ---------------
# Discord's API has no "give me messages by user X since T" endpoint — only
# per-channel history. Purging a spammer by scanning every channel means dozens
# of paginated requests at exactly the moment the account is still spamming, so
# instead the bot remembers message ids as it already sees them in on_message.
#
# The trade-off is deliberate: messages sent before the last bot restart are
# invisible to the index. That gap is acceptable because the bot has to be
# running to detect the honeypot hit in the first place.
#
# Everything here takes an explicit ``now`` so the TTL logic is testable without
# sleeping — see tests/test_message_index.py.
from __future__ import annotations

from collections import defaultdict, deque

# 30 minutes: the honeypot's purge window.
DEFAULT_TTL_SECONDS = 30 * 60

# Hard cap per user so one spamming account cannot grow the index without bound.
# 500 messages in 30 minutes is far beyond any human, and well past the point
# where a purge is going to be complete anyway.
DEFAULT_MAX_PER_USER = 500

# How far back record() looks when rejecting a duplicate message id. Gateway
# re-deliveries arrive in a burst, so a short tail is enough.
_DEDUPE_LOOKBACK = 64


class RecentMessageIndex:
    """
    Ring buffer of ``(timestamp, channel_id, message_id)`` per user.

    Pruning is lazy: entries expire when the index is read or explicitly pruned,
    which keeps ``record()`` (called for every message on the guild) down to an
    append and an occasional popleft.
    """

    def __init__(
        self,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_per_user: int = DEFAULT_MAX_PER_USER,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_per_user = max_per_user
        self._by_user: dict[int, deque[tuple[float, int, int]]] = defaultdict(
            lambda: deque(maxlen=self.max_per_user)
        )

    # ---------------- writing ----------------

    def record(self, *, user_id: int, channel_id: int, message_id: int, now: float) -> None:
        """Remember one message. Duplicate message ids are ignored."""
        bucket = self._by_user[user_id]
        # Dedupe against the tail only. A gateway reconnect can re-deliver the
        # last few messages, and deleting the same id twice raises NotFound
        # during a purge — but scanning the whole bucket on every message would
        # make a spam wave quadratic, which is exactly when we can least afford it.
        if bucket:
            tail = list(bucket)[-_DEDUPE_LOOKBACK:]
            if any(m == message_id for _, _, m in tail):
                return
        bucket.append((now, channel_id, message_id))

    # ---------------- reading ----------------

    def _live_entries(self, user_id: int, window_seconds: int, now: float):
        """Entries for one user that are inside BOTH the TTL and the window."""
        bucket = self._by_user.get(user_id)
        if not bucket:
            return []
        # The window can never reach further back than the TTL — we simply do
        # not have that data, and pretending otherwise would silently under-report.
        effective = min(window_seconds, self.ttl_seconds)
        cutoff = now - effective
        return [e for e in bucket if e[0] > cutoff]

    def recent_for_user(
        self, user_id: int, *, window_seconds: int, now: float
    ) -> list[tuple[int, int]]:
        """``[(channel_id, message_id), ...]`` for one user, oldest first."""
        return [(c, m) for _, c, m in self._live_entries(user_id, window_seconds, now)]

    def recent_for_user_by_channel(
        self, user_id: int, *, window_seconds: int, now: float
    ) -> dict[int, list[int]]:
        """
        Same data grouped as ``{channel_id: [message_id, ...]}``.

        Discord's bulk delete is per-channel, so this is the shape the purge
        actually needs.
        """
        out: dict[int, list[int]] = {}
        for _, channel_id, message_id in self._live_entries(user_id, window_seconds, now):
            out.setdefault(channel_id, []).append(message_id)
        return out

    # ---------------- maintenance ----------------

    def prune(self, *, now: float) -> int:
        """Drop expired entries. Returns how many were removed."""
        cutoff = now - self.ttl_seconds
        removed = 0
        for user_id in list(self._by_user.keys()):
            bucket = self._by_user[user_id]
            while bucket and bucket[0][0] <= cutoff:
                bucket.popleft()
                removed += 1
            if not bucket:
                del self._by_user[user_id]
        return removed

    def forget_user(self, user_id: int) -> None:
        """Drop everything we know about one user (called after a purge)."""
        self._by_user.pop(user_id, None)

    # ---------------- introspection ----------------

    def size(self) -> int:
        return sum(len(b) for b in self._by_user.values())

    def user_count(self) -> int:
        return len(self._by_user)

    def stats(self) -> dict[str, int]:
        return {
            "messages": self.size(),
            "users": self.user_count(),
            "ttl_seconds": self.ttl_seconds,
            "max_per_user": self.max_per_user,
        }
