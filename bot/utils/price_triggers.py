"""Pure brand-word recognition for automatic price replies."""

import re
import unicodedata
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from time import monotonic
from typing import TypeVar

_INPUT_LIMIT = 8000
_BRAND = re.compile(r"monster(?:ům|em|ů|a|u|y)?|kofol(?:ou|a|u|y|e|o)", re.IGNORECASE)
_URL = re.compile(
    r"\b[a-z][a-z0-9+.-]*://[^\s<>]+" r"|\b(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#][^\s<>]*)?",
    re.IGNORECASE,
)
_Key = TypeVar("_Key")


def _word_character(character: str) -> bool:
    """Include combining marks so Unicode accents cannot create a boundary."""
    return (
        character.isalnum() or character == "_" or unicodedata.category(character).startswith("M")
    )


def _without_pasted_context(text: str) -> str:
    """Skip Discord quotes and Markdown code without interpreting their contents."""
    plain: list[str] = []
    index = 0
    while index < len(text):
        if index == 0 or text[index - 1] == "\n":
            line_end = text.find("\n", index)
            if line_end < 0:
                line_end = len(text)
            line = text[index:line_end].lstrip(" \t")
            if line.startswith(">>>"):
                break
            if line.startswith(">"):
                plain.append("\n")
                index = line_end + 1
                continue
        if text[index] == "`" or text.startswith("~~~", index):
            end = index + 1
            while end < len(text) and text[end] == text[index]:
                end += 1
            marker = text[index:end]
            closing = text.find(marker, end)
            plain.append(" ")
            index = len(text) if closing < 0 else closing + len(marker)
            continue
        plain.append(text[index])
        index += 1
    return "".join(plain)


def trigger_products(content: str) -> tuple[str, ...]:
    """Recognize complete Czech brand words in at most 8000 message characters.

    URLs, Markdown code and Discord quote lines are excluded. One boundary
    character beyond the limit is checked to avoid turning a clipped word into
    a valid trigger.
    """
    text = content[:_INPUT_LIMIT]
    if len(content) > _INPUT_LIMIT and _word_character(content[_INPUT_LIMIT]):
        end = len(text)
        while end and _word_character(text[end - 1]):
            end -= 1
        text = text[:end]
    text = unicodedata.normalize("NFC", text)
    text = _URL.sub(" ", _without_pasted_context(text))
    products: dict[str, None] = {}
    for match in _BRAND.finditer(text):
        start, end = match.span()
        if start and (_word_character(text[start - 1]) or text[start - 1] == "@"):
            continue
        if end < len(text) and _word_character(text[end]):
            continue
        key = "monster" if match.group().lower().startswith("monster") else "kofola"
        products[key] = None
    return tuple(products)


def _prune_expired(store: OrderedDict[_Key, float], now: float) -> None:
    # Each store has one duration and insertion order follows the monotonic clock.
    while store and next(iter(store.values())) <= now:
        store.popitem(last=False)


def _remember(store: OrderedDict[_Key, float], key: _Key, expiry: float, limit: int) -> None:
    store.pop(key, None)
    if len(store) >= limit:
        store.popitem(last=False)
    store[key] = expiry


class TriggerCooldown:
    """Bounded process-local cooldown claimed synchronously before async delivery.

    Channels are limited per product; a user's limit spans products and channels.
    A claim containing several products consumes the user limit only once. The
    oldest remembered claims are evicted when either store reaches its bound.
    """

    def __init__(
        self,
        channel_seconds: float = 600,
        user_seconds: float = 30,
        clock: Callable[[], float] = monotonic,
        max_entries: int = 4096,
        *,
        user_hourly_limit: int | None = None,
        user_daily_limit: int | None = None,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        for limit in (user_hourly_limit, user_daily_limit):
            if limit is not None and limit < 1:
                raise ValueError("user limits must be positive")
        self._channel_seconds = channel_seconds
        self._user_seconds = user_seconds
        self._clock = clock
        self._max_entries = max_entries
        self._user_hourly_limit = user_hourly_limit
        self._user_daily_limit = user_daily_limit
        self._channels: OrderedDict[tuple[int, str], float] = OrderedDict()
        self._users: OrderedDict[int, float] = OrderedDict()
        # Rolling per-user history, so one person cannot keep the bot posting
        # price embeds by naming a different product every cooldown window.
        self._history: OrderedDict[int, deque[float]] = OrderedDict()

    def _over_rolling_limit(self, user_id: int, now: float) -> bool:
        history = self._history.get(user_id)
        if not history:
            return False
        while history and history[0] <= now - 86400:
            history.popleft()
        if not history:
            self._history.pop(user_id, None)
            return False
        if self._user_daily_limit is not None and len(history) >= self._user_daily_limit:
            return True
        hourly = sum(stamp > now - 3600 for stamp in history)
        return self._user_hourly_limit is not None and hourly >= self._user_hourly_limit

    def claim(self, channel_id: int, user_id: int, keys: Iterable[str]) -> tuple[str, ...]:
        """Reserve allowed keys immediately; rejected claims never refresh expiry."""
        now = self._clock()
        _prune_expired(self._channels, now)
        _prune_expired(self._users, now)
        if user_id in self._users or self._over_rolling_limit(user_id, now):
            return ()
        allowed = tuple(
            key for key in dict.fromkeys(keys) if (channel_id, key) not in self._channels
        )
        if not allowed:
            return ()
        for key in allowed:
            _remember(
                self._channels,
                (channel_id, key),
                now + self._channel_seconds,
                self._max_entries,
            )
        _remember(self._users, user_id, now + self._user_seconds, self._max_entries)
        if self._user_hourly_limit is not None or self._user_daily_limit is not None:
            history = self._history.pop(user_id, None) or deque(maxlen=64)
            history.append(now)
            if len(self._history) >= self._max_entries:
                self._history.popitem(last=False)
            self._history[user_id] = history
        return allowed
