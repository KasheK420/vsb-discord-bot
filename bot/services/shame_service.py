"""One place that records a moderation action and posts it to the Hall of Shame.

Before 2026-11-07 every path wrote to ``shame_events`` on its own *and*
``HallOfShameCog`` listened to ``on_member_ban`` / ``on_member_update``, so a
ban or timeout done by the bot was counted twice (8 duplicates in production),
listener rows had no reason or moderator, kicks were never recorded (the
listener called ``.flatten()``, which discord.py 2 no longer has), and the
Hall of Shame channel only ever saw honeypot catches.

Now:
* actions the bot performs are recorded by the code that performs them, via
  :func:`record_action`, with the real moderator and reason;
* actions done by people in the Discord UI (or other bots) arrive through the
  audit log listener in ``HallOfShameCog``, which skips the bot's own entries.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

from bot.services.shame_reporter import ShameAction, get_shame_reporter

logger = logging.getLogger(__name__)

KINDS = ("warn", "timeout", "kick", "ban")

ACTION_LABELS = {
    "warn": "Varování",
    "timeout": "Timeout",
    "kick": "Vyhození ze serveru",
    "ban": "Ban",
}

SEVERITY = {"warn": "warn", "timeout": "warn", "kick": "block", "ban": "block"}


def kind_for_moderation_action(action: str) -> str | None:
    """Map an automod action to a shame kind; ``None`` = nothing happened to the user.

    ``review_only`` / ``none`` used to be stored as a warning although nobody
    acted on the message.
    """
    if action.startswith("timeout:"):
        return "timeout"
    return {"dm_warning": "warn", "kick": "kick", "ban": "ban"}.get(action)


def _as_user(bot: Any, user: Any) -> Any:
    """Something with ``id``, ``mention``, ``display_avatar`` and ``__str__``."""
    if hasattr(user, "mention") and hasattr(user, "display_avatar"):
        return user
    uid = int(getattr(user, "id", user))
    cached = bot.get_user(uid) if bot is not None and hasattr(bot, "get_user") else None
    if cached is not None:
        return cached
    return _Placeholder(uid)


class _Placeholder(SimpleNamespace):
    def __init__(self, uid: int) -> None:
        super().__init__(id=uid, mention=f"<@{uid}>", display_avatar=SimpleNamespace(url=None))

    def __str__(self) -> str:
        return f"Uživatel {self.id}"


async def record_action(
    bot: Any,
    *,
    user: Any,
    kind: str,
    reason: str = "",
    moderator: Any = None,
    channel_id: int | None = None,
    content: str = "",
    rule: str | None = None,
    action_label: str | None = None,
    report: bool = True,
) -> bool:
    """Store the event and (optionally) post it to the shame channel. Never raises."""
    if kind not in KINDS:
        return False
    from bot.database.database_service import database_service
    from bot.database.queries.shame_queries import ShameQueries

    actor = _as_user(bot, user)
    moderator_id = int(getattr(moderator, "id", moderator)) if moderator else None
    stored = False
    pool = getattr(database_service, "pool", None)
    if pool is not None:
        try:
            await ShameQueries.add_event(
                pool,
                user_id=int(actor.id),
                kind=kind,
                reason=(reason or "")[:500] or None,
                moderator_id=moderator_id,
            )
            stored = True
        except Exception as e:
            logger.warning("[Shame] storing %s for %s failed: %s", kind, actor.id, e)

    reporter = get_shame_reporter()
    if report and reporter is not None:
        try:
            await reporter.report(
                ShameAction(
                    actor=actor,
                    action=action_label or ACTION_LABELS[kind],
                    rule=rule or (reason or ACTION_LABELS[kind])[:200],
                    reason=reason if rule else "",
                    channel_id=channel_id,
                    content=content,
                    severity=SEVERITY[kind],
                    moderator=_as_user(bot, moderator) if moderator else None,
                )
            )
        except Exception as e:
            logger.debug("[Shame] report failed: %s", e)
    return stored
