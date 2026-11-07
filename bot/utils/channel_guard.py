# bot/utils/channel_guard.py
#
# Channels the bot must never write to.
#
# This is the **honeypot**: a trap room with a single rule: whoever writes here
# gets punished. A bot message has no place there, for two reasons. First, it
# muddies the signal: the channel should be empty except for one warning, so it
# is obvious at a glance that nobody writes here. Second, the bot could be used
# as a tool: whoever gets it to post something there creates noise in the trap
# in which real enforcement actions get lost.
#
# Why a global guard instead of a check at every send
# ---------------------------------------------------
# A check at the call site only protects the places someone has found. The
# threat does not come from commands, though, but from **configuration**:
# welcome messages, keyword reactions, scheduled messages and panel publishing
# all take the channel ID from `bot_config`, which is edited from the web. If
# someone sets the honeypot there, by mistake or on purpose, the bot starts
# writing there and no command-level check catches it.
#
# In discord.py all channel types (TextChannel, Thread, DMChannel...) share the
# ancestor `discord.abc.Messageable` and inherit `send()` from it. Wrapping this
# single method creates a choke point that every send in the process **must**
# pass through, including code that does not exist yet.
#
# Threads count too: a thread created in the trap has its own ID, but its
# `parent_id` points to the trap, so it is the same place.
#
# The only exception is the standing warning panel. The pass is bound to
# `contextvars`, so it applies to exactly one block of code and does not leak
# into concurrent tasks. Whoever wants it must write
# `async with allow_honeypot_panel():`, which cannot happen by accident.
from __future__ import annotations

import contextlib
import contextvars
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The reason that may pass the guard. Used exclusively by honeypot_cog when
#: publishing and updating its single warning panel.
HONEYPOT_PANEL_REASON = "honeypot-warning-panel"

#: Permission valid for the current task: a pair (reason, task identity).
#:
#: A ContextVar rather than a global variable because the bot runs on asyncio:
#: a global flag set in one coroutine would also apply to concurrent sends from
#: elsewhere, and the guard could be bypassed by accident.
#:
#: The task identity is there as well because `asyncio.create_task()` **copies**
#: the current context. Without it, every task spawned inside an allowed block
#: would carry the permission along and hold it for as long as it ran. With it,
#: the permission applies exactly to the one block of code that asked for it.
_allowed_reason: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar(
    "channel_guard_allowed_reason", default=None
)


def _task_identity() -> int:
    """Identity of the running task; 0 outside asyncio (in practice only in tests)."""
    try:
        import asyncio

        task = asyncio.current_task()
    except RuntimeError:
        return 0
    return id(task) if task is not None else 0


def _panel_allowed_here() -> bool:
    """Does the warning-panel permission apply *in this* task?"""
    current = _allowed_reason.get()
    if current is None:
        return False
    reason, owner = current
    return reason == HONEYPOT_PANEL_REASON and owner == _task_identity()


#: How many times the guard stopped something, per channel. Read by
#: `/honeypot status`; a non-zero value means someone (or something in the
#: configuration) tried to write to the trap, and it is worth finding out what.
_blocked: dict[int, int] = {}

#: An interaction in the trap whose response must stay private. Carries the task
#: identity for the same reason as `_allowed_reason`: the flag applies to handling
#: one command, not to whatever else starts alongside in the meantime.
_force_ephemeral: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "channel_guard_force_ephemeral", default=None
)

#: Allows repeated installation (cog reloads, tests) without stacking wrappers.
_installed = False
_original_send: Any = None
_original_response_send: Any = None
_original_defer: Any = None
_original_webhook_send: Any = None


# --------------------------------------------------------------------------- #
# Pure decision logic (no Discord; tested in tests/test_channel_guard.py)
# --------------------------------------------------------------------------- #


def forbidden_channel_ids(config) -> set[int]:
    """IDs of channels the bot must not send to. Pure function.

    Currently only the honeypot; the return type is a set so more can be added
    (archive, read-only announcements) without touching the callers.
    """
    out: set[int] = set()
    try:
        hp = int(getattr(config, "honeypot_channel_id", 0) or 0)
        if hp > 0:
            out.add(hp)
    except (TypeError, ValueError):
        pass
    return out


def may_send_to(channel_id: int | None, config, *, reason: str | None = None) -> bool:
    """May the bot send a message to this channel?

    ``reason=HONEYPOT_PANEL_REASON`` is the only way to bypass the guard, and it
    is reserved for the standing warning panel.
    """
    if channel_id is None:
        return True
    if reason == HONEYPOT_PANEL_REASON:
        return True
    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return True
    return cid not in forbidden_channel_ids(config)


def refuse_and_log(channel_id: int | None, config, *, kdo: str) -> bool:
    """Return ``True`` and log when the target is a forbidden channel.

    The caller then just does ``return``. Used where the user can be given a
    clear "this is not possible"; the global guard below stops the message
    anyway, but without an explanation.

    We log at WARNING: an attempt to write to the trap means either a bad web
    configuration or someone trying it on. Both need a human to look.
    """
    if may_send_to(channel_id, config):
        return False
    _note_blocked(channel_id)
    logger.warning(
        "[ChannelGuard] %s se pokusil poslat zprávu do zakázaného kanálu %s — zablokováno",
        kdo,
        channel_id,
    )
    return True


def _note_blocked(channel_id: int | None) -> None:
    if channel_id is None:
        return
    with contextlib.suppress(TypeError, ValueError):
        cid = int(channel_id)
        _blocked[cid] = _blocked.get(cid, 0) + 1


def blocked_counts() -> dict[int, int]:
    """Copy of the blocked-send counter, per channel."""
    return dict(_blocked)


# --------------------------------------------------------------------------- #
# Permitted exception
# --------------------------------------------------------------------------- #


@contextlib.asynccontextmanager
async def allow_honeypot_panel():
    """Inside this block the bot may send the warning panel to the trap.

    The usage is deliberately verbose so it stands out in the code. The token is
    reset afterwards, so neither nested use nor an exception leaves the
    permission dangling.

    The permission applies only to the task that asked for it. A task spawned
    inside the block does **not** inherit it; see the comment on `_allowed_reason`.
    """
    token = _allowed_reason.set((HONEYPOT_PANEL_REASON, _task_identity()))
    try:
        yield
    finally:
        _allowed_reason.reset(token)


# --------------------------------------------------------------------------- #
# Global guard over discord.abc.Messageable.send
# --------------------------------------------------------------------------- #


def _channel_ids_of(messageable: Any) -> tuple[int | None, int | None]:
    """(own ID, parent ID) for anything ``send`` can be called on.

    ``Messageable`` itself has no ID: for DMs it lives on the bound channel,
    which is created lazily. There is no point waiting for it: a DM is never
    the trap, so ``(None, None)`` correctly means "let it through".
    """
    cid = getattr(messageable, "id", None)
    parent = getattr(messageable, "parent_id", None)
    return (cid if isinstance(cid, int) else None, parent if isinstance(parent, int) else None)


def interaction_channel_ids(interaction: Any) -> tuple[int | None, int | None]:
    """(channel ID, parent ID) for an interaction: where the response would land."""
    cid = getattr(interaction, "channel_id", None)
    channel = getattr(interaction, "channel", None)
    parent = getattr(channel, "parent_id", None)
    return (cid if isinstance(cid, int) else None, parent if isinstance(parent, int) else None)


def is_forbidden_interaction(interaction: Any, config) -> bool:
    """Would a public response to this interaction land in the trap?"""
    cid, parent = interaction_channel_ids(interaction)
    forbidden = forbidden_channel_ids(config)
    if not forbidden:
        return False
    return cid in forbidden or (parent is not None and parent in forbidden)


def install_global_guard(bot) -> bool:
    """Close every path through which something can be written to the trap. Idempotent.

    The config is read at send time, not now: `honeypot_channel_id` can change
    at runtime from the web, and the guard must follow the current state, not
    the one at startup.

    Two different paths are guarded, because Discord has two different APIs:

    * ``Messageable.send``: ordinary messages. Forbidden channels are **refused**.
    * interaction responses (slash commands, buttons): these do not go through
      ``Messageable.send`` but straight to the interaction endpoint. Refusing
      makes no sense here: the user would be left with "the application did
      not respond" and nobody would learn why. Instead the response is
      **forced to be ephemeral**: the bot replies only to the person who asked
      and nothing lands in the channel.
    """
    global _installed, _original_send, _original_response_send, _original_defer
    global _original_webhook_send

    import discord

    if _installed:
        return False

    def _forbidden_here(cid: int | None, parent: int | None) -> bool:
        cfg = getattr(bot, "config", None)
        forbidden = forbidden_channel_ids(cfg)
        if not forbidden:
            return False
        return cid in forbidden or (parent is not None and parent in forbidden)

    # ---- 1) ordinary messages ----

    original = discord.abc.Messageable.send
    _original_send = original

    async def guarded_send(self, *args, **kwargs):
        cid, parent = _channel_ids_of(self)
        if cid is not None and _forbidden_here(cid, parent) and not _panel_allowed_here():
            _note_blocked(cid)
            logger.warning(
                "[ChannelGuard] ZASTAVENO odeslání do nástražné místnosti "
                "(kanál %s, rodič %s). Někdo nebo něco se pokusilo bota "
                "donutit psát do pasti.",
                cid,
                parent,
            )
            raise ForbiddenChannelError(cid)
        return await original(self, *args, **kwargs)

    discord.abc.Messageable.send = guarded_send  # type: ignore[method-assign]

    # ---- 2) interaction responses ----

    _original_response_send = discord.InteractionResponse.send_message
    _original_defer = discord.InteractionResponse.defer
    _original_webhook_send = discord.Webhook.send

    def _mark_and_log(cid: int | None, co: str) -> None:
        _note_blocked(cid)
        _force_ephemeral.set(_task_identity())
        logger.warning(
            "[ChannelGuard] %s v nástražné místnosti (kanál %s) — vynuceno "
            "ephemeral, do kanálu nic nepadne.",
            co,
            cid,
        )

    async def guarded_response_send(self, *args, **kwargs):
        cid, parent = interaction_channel_ids(getattr(self, "_parent", None))
        if _forbidden_here(cid, parent) and not kwargs.get("ephemeral"):
            kwargs["ephemeral"] = True
            _mark_and_log(cid, "odpověď na interakci")
        return await _original_response_send(self, *args, **kwargs)

    async def guarded_defer(self, *args, **kwargs):
        # Defer decides the visibility of *everything* that follows it. If
        # ephemeral is not forced here, the followup ends up public in the trap
        # and nothing can be done about it afterwards.
        #
        # For buttons and modals without ``thinking=True`` discord.py drops
        # ``ephemeral`` (see InteractionResponse.defer). That breaks nothing, but
        # on its own it is not enough. That is why the flag below is set too: it
        # is carried into the followup that continues such a defer and takes
        # effect there.
        cid, parent = interaction_channel_ids(getattr(self, "_parent", None))
        if _forbidden_here(cid, parent) and not kwargs.get("ephemeral"):
            kwargs["ephemeral"] = True
            _mark_and_log(cid, "defer interakce")
        return await _original_defer(self, *args, **kwargs)

    async def guarded_webhook_send(self, *args, **kwargs):
        # The interaction followup webhook carries no channel ID (discord.py
        # builds it only from application_id and the token), so we cannot ask
        # "where will this go". The decision was made earlier in the same task,
        # in send_message or defer, and the flag is carried here with it.
        if _force_ephemeral.get() == _task_identity() and not kwargs.get("ephemeral"):
            kwargs["ephemeral"] = True
        return await _original_webhook_send(self, *args, **kwargs)

    discord.InteractionResponse.send_message = guarded_response_send  # type: ignore[method-assign]
    discord.InteractionResponse.defer = guarded_defer  # type: ignore[method-assign]
    discord.Webhook.send = guarded_webhook_send  # type: ignore[method-assign]

    _installed = True
    logger.info(
        "[ChannelGuard] globální stráž nainstalována (Messageable.send, "
        "InteractionResponse.send_message/defer, Webhook.send)"
    )
    return True


def uninstall_global_guard() -> None:
    """Restore the original methods. Exists for tests, not for production."""
    global _installed, _original_send, _original_response_send, _original_defer
    global _original_webhook_send

    import discord

    if not _installed:
        return
    if _original_send is not None:
        discord.abc.Messageable.send = _original_send  # type: ignore[method-assign]
    if _original_response_send is not None:
        discord.InteractionResponse.send_message = (  # type: ignore[method-assign]
            _original_response_send
        )
    if _original_defer is not None:
        discord.InteractionResponse.defer = _original_defer  # type: ignore[method-assign]
    if _original_webhook_send is not None:
        discord.Webhook.send = _original_webhook_send  # type: ignore[method-assign]
    _installed = False
    _original_send = None
    _original_response_send = None
    _original_defer = None
    _original_webhook_send = None


class ForbiddenChannelError(RuntimeError):
    """A send to a forbidden channel.

    Inherits from ``RuntimeError``, not ``discord.HTTPException``: callers that
    catch ``HTTPException`` handle Discord outages and would swallow this as a
    transient error. This is not transient and must be visible.
    """

    def __init__(self, channel_id: int):
        self.channel_id = channel_id
        super().__init__(f"Kanál {channel_id} je nástražná místnost — bot do něj nesmí psát.")
