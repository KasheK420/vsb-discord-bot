# bot/utils/nudge.py
#
# Wake-up signals for the bot's polling loops (docs/2026-07-28-kontrakt-ovladani.md,
# section "Šťouch").
#
# The web talks to the bot through database queues, which is what makes the
# control path survive a bot restart. The cost is latency: a moderator would
# otherwise wait for the next poll. A nudge removes that wait WITHOUT becoming a
# second source of truth — it carries no data, only "look at your queue now".
#
# Consequences of that design, all deliberate:
#   * a lost nudge is harmless. The loop still fires on its own interval, so the
#     web may fire and forget with a 1 s timeout and ignore any failure;
#   * a duplicated nudge is harmless. The event is level-triggered and cleared
#     by the waiter, so ten nudges collapse into one extra pass;
#   * a nudge for an unknown target is refused here rather than silently
#     dropped, so a typo in the web shows up as a 400 instead of "nothing
#     happens, sometimes".
from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

# The three loops that can be woken. Keep in sync with the contract's
# ``{"co": "actions" | "panels" | "config"}``.
NUDGE_TARGETS: tuple[str, ...] = ("actions", "panels", "config")

_events: dict[str, asyncio.Event] = {}
_counts: dict[str, int] = {}


def normalize_target(value: Any) -> str | None:
    """
    ``value`` -> a known target name, or None.

    Pure and forgiving about case/whitespace only; an unknown word is never
    coerced into a valid target, because "wake the wrong loop" is worse than
    "tell the caller it was wrong".
    """
    if not isinstance(value, str):
        return None
    name = value.strip().lower()
    return name if name in NUDGE_TARGETS else None


def event_for(target: str) -> asyncio.Event:
    """The (lazily created) event object for a known target."""
    if target not in NUDGE_TARGETS:
        raise ValueError(f"unknown nudge target: {target!r}")
    event = _events.get(target)
    if event is None:
        event = asyncio.Event()
        _events[target] = event
    return event


def nudge(target: Any) -> bool:
    """
    Signal a loop to run its next pass immediately.

    Returns True when a known target was signalled. Never raises and never
    blocks — it is called from an HTTP handler that must answer in milliseconds.
    """
    name = normalize_target(target)
    if name is None:
        return False
    try:
        event_for(name).set()
    except Exception as e:  # pragma: no cover - defensive
        logger.debug("[Nudge] setting %s failed: %s", name, e)
        return False
    _counts[name] = _counts.get(name, 0) + 1
    return True


async def wait_for_nudge(target: str, timeout: float) -> bool:
    """
    Sleep up to ``timeout`` seconds, returning early when nudged.

    Returns True when the wait ended because of a nudge, False on timeout.
    Cancellation propagates untouched so ``cog_unload`` still stops the loop.
    """
    name = normalize_target(target)
    if name is None:
        await asyncio.sleep(timeout)
        return False
    event = event_for(name)
    # asyncio.timeout, not wait_for: on Python 3.11 wait_for swallows a
    # cancel that arrives while the event is being set (fixed in 3.12), so a
    # nudge during cog_unload left the loop running forever.
    try:
        async with asyncio.timeout(timeout):
            await event.wait()
    except TimeoutError:
        # asyncio.TimeoutError is an alias of TimeoutError on 3.11+.
        return False
    event.clear()
    return True


def nudge_stats() -> dict[str, int]:
    """How many nudges each target has received in this process (for /diag)."""
    return {name: _counts.get(name, 0) for name in NUDGE_TARGETS}


def reset_nudges() -> None:
    """
    Drop every event object and counter.

    Only for tests: an :class:`asyncio.Event` awaited under one event loop must
    not be reused under another, and each test runs its own loop.
    """
    _events.clear()
    _counts.clear()
