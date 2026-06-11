# bot/utils/temp_voice_logic.py
#
# Pure, Discord/DB-free helpers for the temporary (join-to-create) voice cog.
# Kept separate so they are trivially unit-testable (see tests/test_temp_voice.py).
from __future__ import annotations

from collections.abc import Sequence

# Discord channel names are limited to 100 chars; we keep a comfortable margin
# because the prefix emoji + space already consume a few code points.
MAX_CHANNEL_NAME = 100
_PREFIX = "🔊 "
_MAX_NAME_BODY = MAX_CHANNEL_NAME - len(_PREFIX)

# Discord voice channel user-limit bounds (0 = unlimited).
MIN_USER_LIMIT = 0
MAX_USER_LIMIT = 99


def temp_channel_name(display_name: str) -> str:
    """Build the temporary voice channel name from a member's display name.

    * Always prefixed with ``🔊 `` so temp channels are visually grouped.
    * Whitespace is collapsed/trimmed; an empty name falls back to ``uživatel``.
    * Truncated so the whole thing fits within Discord's 100-char limit.
    """
    cleaned = " ".join((display_name or "").split()).strip()
    if not cleaned:
        cleaned = "uživatel"
    if len(cleaned) > _MAX_NAME_BODY:
        cleaned = cleaned[:_MAX_NAME_BODY].rstrip()
    return f"{_PREFIX}{cleaned}"


def sanitize_rename(new_name: str) -> str:
    """Validate/normalise a user-supplied rename for their temp channel.

    Returns the cleaned name (no forced emoji prefix — the owner may rename it to
    whatever they like). Raises ``ValueError`` on an empty/over-long name.
    """
    cleaned = " ".join((new_name or "").split()).strip()
    if not cleaned:
        raise ValueError("Název nesmí být prázdný.")
    if len(cleaned) > MAX_CHANNEL_NAME:
        raise ValueError(f"Název může mít nejvýše {MAX_CHANNEL_NAME} znaků.")
    return cleaned


def clamp_user_limit(limit: int) -> int:
    """Clamp a requested voice user-limit into Discord's valid range [0, 99].

    0 means unlimited. Values below 0 are treated as 0; above 99 are capped.
    """
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return MIN_USER_LIMIT
    if n < MIN_USER_LIMIT:
        return MIN_USER_LIMIT
    if n > MAX_USER_LIMIT:
        return MAX_USER_LIMIT
    return n


def is_owner(owner_id: int, user_id: int) -> bool:
    """True only when ``user_id`` is the recorded owner of the temp channel."""
    try:
        return int(owner_id) == int(user_id)
    except (TypeError, ValueError):
        return False


def can_claim_ownership(
    current_owner_id: int, present_member_ids: Sequence[int], claimer_id: int
) -> bool:
    """Pure: may ``claimer_id`` take over ownership of a temp channel?

    Ownership can be claimed only when the current owner is **no longer
    present** in the channel, the claimer **is** present, and the claimer is
    not already the owner. ``present_member_ids`` are the human members
    currently sitting in the channel.
    """
    try:
        owner = int(current_owner_id)
        claimer = int(claimer_id)
    except (TypeError, ValueError):
        return False
    present = {int(m) for m in present_member_ids if m is not None}
    if claimer not in present:
        return False
    if claimer == owner:
        return False
    return owner not in present


def pick_new_owner(leaving_owner_id: int, remaining_member_ids: Sequence[int]) -> int | None:
    """Pure: when the owner leaves, choose the next owner from those who stay.

    Returns the first remaining human member id (deterministic for tests), or
    ``None`` if nobody (other than the leaver) is left — in which case the
    channel will be torn down anyway.
    """
    try:
        leaving = int(leaving_owner_id)
    except (TypeError, ValueError):
        leaving = None
    candidates = [int(m) for m in remaining_member_ids if m is not None and int(m) != leaving]
    return candidates[0] if candidates else None


def should_delete_channel(member_ids: Sequence[int]) -> bool:
    """Decide whether an *existing* temp voice channel should be torn down.

    A temp channel is deleted as soon as it has no human members left. ``None``
    is treated as "no members" (defensive — a missing channel is also empty).
    """
    if not member_ids:
        return True
    return len([m for m in member_ids if m is not None]) == 0
