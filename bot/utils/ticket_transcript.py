# bot/utils/ticket_transcript.py
#
# Ticket transcripts: the pure part (no Discord, no database).
#
# WHY THIS MODULE EXISTS
# ----------------------
# Until 2026-07-29 only four lifecycle events (open / claim / close / reopen)
# were written to `support_ticket_messages`. The actual conversation between the
# member and the team was not kept anywhere, so "reading a ticket" on the web
# meant opening Discord. The `on_message` listener in the ticket cog changes
# that, and because it runs on EVERY message on a 3,500-member server,
# everything that can be computed without I/O lives here: pure functions can be
# tested and, above all, read.
#
# WHAT IS STORED AND WHAT IS NOT (agreed with the product owner)
# --------------------------------------------------------------
#   stored:     message text, author id, time, attachment NAME and URL
#   not stored: file contents, message edits, reactions, deletions
#
# Attachments go into the SAME row as the text, not into a separate
# `kind='attachment'`. Reason: an attachment without the sentence it belongs to
# makes no sense ("here it is" + a screenshot is one thought), and two rows with
# the same author and time would have to be merged again on the web so the
# bubble does not look split. One message = one row is also what makes
# retention and deletion trivial.
#
# ATTACHMENT LINKS HAVE A LIMITED LIFETIME. Since 2024 Discord signs CDN URLs
# (`?ex=&is=&hm=`) and rejects them after roughly 24 hours. We store them in
# full, because without the signature they do not work at all, but the web must
# say that an older link may open nothing; otherwise it looks like a broken app.
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

# --------------------------------------------------------------------------- #
# Record kinds (`support_ticket_messages.kind`)
# --------------------------------------------------------------------------- #

KIND_OPEN = "open"
KIND_CLAIM = "claim"
KIND_CLOSE = "close"
KIND_REOPEN = "reopen"
#: An actual message in the thread; the new part.
KIND_MESSAGE = "message"
#: One-time notice that the conversation is being archived. Also serves as the
#: "this ticket already got the notice" flag, see :func:`needs_archive_notice`.
KIND_NOTICE = "notice"
#: Tombstone after the retention purge; without it a deleted transcript would
#: look the same as a ticket from before archiving existed.
KIND_PURGED = "purged"

#: Kinds that carry text written by a person (and so may be shown as a bubble).
TEXT_KINDS: frozenset[str] = frozenset({KIND_OPEN, KIND_MESSAGE})

# --------------------------------------------------------------------------- #
# Lengths
# --------------------------------------------------------------------------- #

#: The same cap `add_message` has used for `open` from the start. Discord allows
#: 2000 characters per message (4000 with Nitro), so this limit really only
#: truncates the exception, not normal traffic.
MAX_CONTENT_LEN = 2000

#: Truncation must be VISIBLE. A silent `[:2000]` turns "ne, tohle nedělej" into
#: "ne, tohle" and nobody notices the rest is missing.
TRUNCATION_SUFFIX = "… [zkráceno]"

#: How many characters of text are worth keeping when attachments eat almost the
#: whole cap. Below this number everything is truncated together, so at least the
#: start of the sentence survives; otherwise ten long CDN links would leave one
#: syllable of text.
MIN_BODY_BUDGET = 120

ATTACHMENT_PREFIX = "[příloha] "
STICKER_PREFIX = "[nálepka] "
#: A message with no text and no attachment, containing only embedded content.
#: An empty row on the web would be worse than nothing; it would look like a
#: write error.
EMBED_MARKER = "[vložený obsah bez textu]"

_MAX_LABEL = 100

# --------------------------------------------------------------------------- #
# Configuration (`tickets` section in `bot_config`)
# --------------------------------------------------------------------------- #

#: Default retention. 90 days ≈ a quarter: in practice a closed ticket gets
#: reopened within a few weeks (ban appeal, "the same thing is happening to me
#: again"), after a quarter practically never. It is also short enough that a
#: year-old private conversation serving no purpose does not sit on the server;
#: data minimization is not just a phrase, these are students' messages about
#: their problems. Ticket metadata (who, when, subject, status) is kept forever,
#: only the content is deleted.
DEFAULT_RETENTION_DAYS = 90

TICKETS_DEFAULTS: dict[str, Any] = {
    # Archiving switch. If it turns out people mind, it can be turned off from
    # the web without deploying a new bot version.
    "archive_messages": True,
    "retention_days": DEFAULT_RETENTION_DAYS,
    # The purge can be disabled separately, e.g. while debugging why something is missing.
    "purge_enabled": True,
}

_MIN_RETENTION_DAYS = 1
_MAX_RETENTION_DAYS = 3650


def _as_bool(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "ano", "yes", "on"}:
            return True
        if low in {"false", "0", "ne", "no", "off"}:
            return False
    return fallback


def normalize_tickets_config(raw: Any) -> dict[str, Any]:
    """
    Take what the web wrote and return a COMPLETE and safe ticket configuration.

    Never raises and never returns a partial dict; the caller may index it
    without `.get()`. Same pattern as `normalize_messages_config`.
    """
    src: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}

    days: Any = src.get("retention_days", DEFAULT_RETENTION_DAYS)
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        days_int = DEFAULT_RETENTION_DAYS
    days_int = max(_MIN_RETENTION_DAYS, min(_MAX_RETENTION_DAYS, days_int))

    return {
        "archive_messages": _as_bool(src.get("archive_messages"), True),
        "retention_days": days_int,
        "purge_enabled": _as_bool(src.get("purge_enabled"), True),
    }


# --------------------------------------------------------------------------- #
# Notices to members
# --------------------------------------------------------------------------- #


def archive_notice(retention_days: int = DEFAULT_RETENTION_DAYS) -> str:
    """
    The sentence a member must see BEFORE they start writing.

    Storing people's private conversation with a moderator without telling them
    is well over the line, even if it is "just" support. The text deliberately
    says three things: that it is stored, who will see it (the team, also
    outside Discord) and how long it stays there.
    """
    return (
        "Zprávy z tohohle vlákna se ukládají do databáze bota a tým si je může "
        "přečíst i ve webové administraci — u příloh se ukládá název a odkaz. "
        f"Po zavření ticketu se přepis po {retention_days} dnech maže. "
        "Neposílej sem hesla ani nic, co nechceš mít zapsané."
    )


#: Short variant for the panel where tickets are created. The bullet must be
#: short, but it must appear before the person clicks, not only in the thread.
PANEL_NOTICE_LINE = "• Zprávy ve vlákně se **ukládají** a tým je vidí i ve webové administraci"


def needs_archive_notice(existing_kinds: Iterable[str]) -> bool:
    """
    Should this (already running) ticket get the archiving notice?

    Idempotence relies on the ``kind='notice'`` record in the database, not on
    an in-memory flag; a bot restart must not mean a second copy of the same
    notice in the thread.
    """
    return KIND_NOTICE not in {str(k) for k in existing_kinds}


# --------------------------------------------------------------------------- #
# Ticket thread detection
# --------------------------------------------------------------------------- #


def is_ticket_thread(channel_id: Any, known_threads: Mapping[int, int]) -> bool:
    """
    Is this thread a ticket? Answered from memory, without a database query.

    ``known_threads`` maps ``thread_id -> ticket_id`` and is owned by the cog:
    filled at startup and updated when a ticket is created/closed/reopened.
    Detecting a ticket by the thread NAME would be tempting and wrong: anyone
    with the manage-threads permission can rename it.
    """
    try:
        return int(channel_id) in known_threads
    except (TypeError, ValueError):
        return False


def should_archive_message(
    *,
    in_guild: bool,
    is_thread: bool,
    thread_id: Any,
    known_threads: Mapping[int, int],
    author_is_bot: bool,
    is_system_message: bool,
    archiving_enabled: bool = True,
) -> bool:
    """
    The whole `on_message` filter in one place, so it can be tested without Discord.

    The order deliberately starts with the cheapest check: the vast majority of
    messages on the server are not in a thread and stop at the first `if`.
    """
    if not is_thread or not in_guild:
        return False
    if not is_ticket_thread(thread_id, known_threads):
        return False
    if author_is_bot or is_system_message:
        return False
    return archiving_enabled


# --------------------------------------------------------------------------- #
# Building the content
# --------------------------------------------------------------------------- #


def truncate_content(text: str, limit: int = MAX_CONTENT_LEN) -> str:
    """Truncate to ``limit`` characters so the result shows that it was truncated."""
    if len(text) <= limit:
        return text
    if limit <= len(TRUNCATION_SUFFIX):
        # A cap so small the marker does not fit; a bare cut is better than
        # output longer than the caller allowed.
        return text[:limit]
    return text[: limit - len(TRUNCATION_SUFFIX)].rstrip() + TRUNCATION_SUFFIX


def _label(name: Any) -> str:
    """Attachment name as a single safe line."""
    text = " ".join(str(name or "").split()).strip()
    if not text:
        return "soubor"
    return text[:_MAX_LABEL]


def format_attachment(name: Any, url: Any) -> str:
    """A single attachment as the line `[příloha] name — url`."""
    link = " ".join(str(url or "").split()).strip()
    if not link:
        return f"{ATTACHMENT_PREFIX}{_label(name)}"
    return f"{ATTACHMENT_PREFIX}{_label(name)} — {link}"


def build_message_content(
    text: Any,
    attachments: Sequence[tuple[Any, Any]] = (),
    *,
    sticker_names: Sequence[Any] = (),
    embed_count: int = 0,
    limit: int = MAX_CONTENT_LEN,
) -> str | None:
    """
    Build the stored content of one message, or return ``None`` if there is nothing to store.

    ``None`` matters: a message that leaves nothing (empty text, no attachment)
    must not write an empty row into the transcript. An empty bubble on the web
    looks like a lost message, which is worse than a missing record.

    The text is truncated FIRST, not the attachment list; it would be a shame to
    lose a screenshot link because someone pasted a whole stack trace into the
    ticket.
    """
    body = str(text or "").strip()

    extras: list[str] = [format_attachment(name, url) for name, url in attachments]
    extras += [f"{STICKER_PREFIX}{_label(name)}" for name in sticker_names]

    if not body and not extras and int(embed_count or 0) > 0:
        extras.append(EMBED_MARKER)

    if not body and not extras:
        return None
    if not extras:
        return truncate_content(body, limit)
    extra_block = "\n".join(extras)
    if not body:
        return truncate_content(extra_block, limit)

    budget = limit - len(extra_block) - 1  # -1 for the separating newline
    if budget < MIN_BODY_BUDGET:
        # The attachments alone take almost the whole cap; truncate as a whole.
        return truncate_content(f"{body}\n{extra_block}", limit)
    return f"{truncate_content(body, budget)}\n{extra_block}"


# --------------------------------------------------------------------------- #
# Retention
# --------------------------------------------------------------------------- #


def retention_cutoff(now: datetime, retention_days: int = DEFAULT_RETENTION_DAYS) -> datetime:
    """The moment before which closed tickets lose their transcript."""
    days = normalize_tickets_config({"retention_days": retention_days})["retention_days"]
    return now - timedelta(days=days)


def is_expired(
    closed_at: datetime | None, now: datetime, retention_days: int = DEFAULT_RETENTION_DAYS
) -> bool:
    """
    Should this ticket's transcript be deleted?

    Never for an open ticket (``closed_at is None``): while it is being handled,
    the transcript is working material, not an archive.
    """
    if closed_at is None:
        return False
    return closed_at < retention_cutoff(now, retention_days)


def purge_tombstone(retention_days: int = DEFAULT_RETENTION_DAYS) -> str:
    """Tombstone text that remains in place of the transcript after the purge."""
    return f"transcript purged after {retention_days} days"
