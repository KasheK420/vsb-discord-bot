"""Where the AI may answer publicly. Pure helpers, no Discord or DB access.

People did not want the bot chatting in general, so public AI replies are
limited to an allowlist kept in the ``ai_channels`` bot_config section (web-
and command-editable). Elsewhere a mention gets a short "whisper" offer: a
button whose answer only the asker sees, because Discord has no ephemeral
reply to a plain message and the bot cannot open DMs.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

SECTION = "ai_channels"
OUTSIDE_MODES = ("whisper", "silent")

# Bot channels plus the closed #degeneral room (owner decision 2026-11-07).
DEFAULT_ALLOWED: tuple[int, ...] = (
    782928764027404288,
    1333577821393653833,
    1332463141929615390,
)

DEFAULTS: dict[str, Any] = {
    # Strings, not ints: snowflakes exceed JavaScript's safe integer range and
    # the web editor round-trips this section as JSON.
    "allowed": [str(cid) for cid in DEFAULT_ALLOWED],
    "outside": "whisper",
}


def _ids(values: Any) -> set[int]:
    out: set[int] = set()
    if not isinstance(values, list | tuple | set):
        return out
    for value in values:
        try:
            cid = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if cid > 0:
            out.add(cid)
    return out


def allowed_ids(section: dict[str, Any] | None) -> set[int]:
    """Effective allowlist; a missing key falls back to the defaults.

    An explicitly empty list is respected (AI public replies off everywhere).
    """
    if not isinstance(section, dict) or "allowed" not in section:
        return set(DEFAULT_ALLOWED)
    return _ids(section.get("allowed"))


def outside_mode(section: dict[str, Any] | None) -> str:
    mode = (section or {}).get("outside") if isinstance(section, dict) else None
    return mode if mode in OUTSIDE_MODES else "whisper"


def is_allowed(channel_id: int | None, parent_id: int | None, allowed: Iterable[int]) -> bool:
    """A thread inherits its parent channel's permission."""
    ids = set(allowed)
    return (channel_id is not None and channel_id in ids) or (
        parent_id is not None and parent_id in ids
    )


def with_channel(section: dict[str, Any] | None, channel_id: int, enabled: bool) -> list[str]:
    """New ``allowed`` list after adding/removing one channel, order kept."""
    current = sorted(allowed_ids(section))
    if enabled and channel_id not in current:
        current.append(channel_id)
    if not enabled:
        current = [cid for cid in current if cid != channel_id]
    return [str(cid) for cid in current]
