# bot/database/queries/ticket_queries.py
#
# Persistence for the SUPPORT TICKET system.
#
# The repo's pre-existing schema (schema.sql / 00-init-db.sql / sqlalchemy_models)
# has NO usable `tickets` / `ticket_threads` table — the only occurrences of the
# word "ticket" in the codebase are incidental (comments / unrelated audit text).
# Rather than retro-fit an ambiguous/nonexistent schema, this module owns its own
# clean tables created lazily via CREATE TABLE IF NOT EXISTS:
#
#   * support_tickets          — one row per ticket (opener, thread/channel, state)
#   * support_ticket_messages  — optional transcript / audit log of staff actions
#
# All methods tolerate ``pool is None`` gracefully (DB unavailable -> no-op / empty)
# so the bot keeps running, mirroring the other query modules in this package.
#
# Pure helpers (state machine, staff/permission checks, open-ticket limit) live at
# module level so they can be unit-tested without a database or Discord connection.
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import asyncpg

# --------------------------------------------------------------------------- #
# Pure logic (DB/Discord-free) — unit-tested in tests/test_tickets.py
# --------------------------------------------------------------------------- #

STATE_OPEN = "open"
STATE_CLAIMED = "claimed"
STATE_CLOSED = "closed"

VALID_STATES: frozenset[str] = frozenset({STATE_OPEN, STATE_CLAIMED, STATE_CLOSED})

# A ticket counts against a user's open-ticket limit while it is in any of these
# (i.e. not yet closed) states.
ACTIVE_STATES: frozenset[str] = frozenset({STATE_OPEN, STATE_CLAIMED})

# Maximum number of simultaneously-open tickets a single user may hold.
MAX_OPEN_TICKETS_PER_USER = 1

# Allowed state transitions.
#   open    -> claimed | closed
#   claimed -> closed
#   closed  -> open      (staff can REOPEN a previously-closed ticket)
# Note: reopening is gated additionally by the one-open-ticket-per-user rule at
# the DB level (the partial-unique index), so a reopen fails if the user already
# has another ticket open.
_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    STATE_OPEN: frozenset({STATE_CLAIMED, STATE_CLOSED}),
    STATE_CLAIMED: frozenset({STATE_CLOSED}),
    STATE_CLOSED: frozenset({STATE_OPEN}),
}


def is_valid_state(state: Any) -> bool:
    """Pure: True iff ``state`` is one of the recognised ticket states."""
    return isinstance(state, str) and state in VALID_STATES


def can_transition(current: str, target: str) -> bool:
    """Pure: may a ticket move from ``current`` -> ``target``?

    Unknown states never transition. Closing is terminal (no reopen). A no-op
    transition to the same state is not allowed (callers treat it as a no-change).
    """
    if not is_valid_state(current) or not is_valid_state(target):
        return False
    return target in _ALLOWED_TRANSITIONS.get(current, frozenset())


def is_active_state(state: Any) -> bool:
    """Pure: True iff a ticket in ``state`` still counts as open (not closed)."""
    return isinstance(state, str) and state in ACTIVE_STATES


def is_staff(member_role_ids: Iterable[int], staff_role_ids: Iterable[int]) -> bool:
    """Pure staff check: True iff the member holds at least one configured staff
    role. ``0`` ids are ignored (they are the "unset" sentinel used by config).

    Decoupled from Discord objects so it can be unit-tested: pass in the member's
    role ids and the configured staff role ids.
    """
    staff = {int(r) for r in staff_role_ids if int(r) != 0}
    if not staff:
        return False
    member = {int(r) for r in member_role_ids}
    return not member.isdisjoint(staff)


def can_open_new_ticket(open_ticket_count: int, limit: int = MAX_OPEN_TICKETS_PER_USER) -> bool:
    """Pure: may a user open another ticket given how many they already have open?"""
    try:
        n = int(open_ticket_count)
    except (TypeError, ValueError):
        return False
    return n < int(limit)


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #


class TicketQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS support_tickets(
              id          BIGSERIAL PRIMARY KEY,
              guild_id    BIGINT NOT NULL,
              channel_id  BIGINT NOT NULL,
              thread_id   BIGINT NOT NULL UNIQUE,
              opener_id   BIGINT NOT NULL,
              subject     TEXT,
              state       TEXT NOT NULL DEFAULT 'open',
              claimed_by  BIGINT,
              created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
              closed_at   TIMESTAMPTZ,
              closed_by   BIGINT
            );
            """)
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS support_ticket_messages(
              id         BIGSERIAL PRIMARY KEY,
              ticket_id  BIGINT NOT NULL REFERENCES support_tickets(id) ON DELETE CASCADE,
              author_id  BIGINT NOT NULL,
              kind       TEXT NOT NULL DEFAULT 'message',
              content    TEXT,
              at         TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            # Fast "does this user already have an open ticket?" lookups, and the
            # per-user single-open-ticket guarantee at the DB level (only one
            # non-closed ticket per opener per guild).
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_support_tickets_opener "
                "ON support_tickets(guild_id, opener_id, state);"
            )
            await conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_support_tickets_one_open "
                "ON support_tickets(guild_id, opener_id) WHERE state <> 'closed';"
            )
            # The web reads one ticket's transcript ordered by time; since real
            # messages are stored too, the table will hold not hundreds but tens
            # of thousands of rows. Without this index every opening of the detail
            # view is a seq scan.
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_support_ticket_messages_ticket "
                "ON support_ticket_messages(ticket_id, at);"
            )

    @staticmethod
    async def count_open_for_user(
        pool: asyncpg.Pool | None, *, guild_id: int, opener_id: int
    ) -> int:
        """Number of not-closed tickets a user currently holds in this guild."""
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            val = await conn.fetchval(
                "SELECT COUNT(*) FROM support_tickets "
                "WHERE guild_id=$1 AND opener_id=$2 AND state <> 'closed'",
                guild_id,
                opener_id,
            )
        return int(val or 0)

    @staticmethod
    async def create_ticket(
        pool: asyncpg.Pool | None,
        *,
        guild_id: int,
        channel_id: int,
        thread_id: int,
        opener_id: int,
        subject: str | None = None,
    ) -> dict[str, Any] | None:
        """Insert a new open ticket and return the created row (or None if no DB).

        Relies on the partial unique index to enforce the one-open-ticket rule at
        the DB level; on conflict returns None so the caller can react.
        """
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
            INSERT INTO support_tickets(guild_id, channel_id, thread_id, opener_id, subject, state)
            VALUES ($1, $2, $3, $4, $5, 'open')
            ON CONFLICT DO NOTHING
            RETURNING *
            """,
                guild_id,
                channel_id,
                thread_id,
                opener_id,
                subject,
            )
        return dict(row) if row else None

    @staticmethod
    async def get_by_thread(pool: asyncpg.Pool | None, thread_id: int) -> dict[str, Any] | None:
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM support_tickets WHERE thread_id=$1", thread_id)
        return dict(row) if row else None

    @staticmethod
    async def claim(
        pool: asyncpg.Pool | None, *, thread_id: int, staff_id: int
    ) -> dict[str, Any] | None:
        """Mark an open ticket as claimed. Only transitions from 'open'."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
            UPDATE support_tickets
               SET state='claimed', claimed_by=$2
             WHERE thread_id=$1 AND state='open'
            RETURNING *
            """,
                thread_id,
                staff_id,
            )
        return dict(row) if row else None

    @staticmethod
    async def close(
        pool: asyncpg.Pool | None, *, thread_id: int, closed_by: int
    ) -> dict[str, Any] | None:
        """Close a ticket (from any non-closed state). Idempotent: returns None if
        the ticket was already closed or does not exist."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
            UPDATE support_tickets
               SET state='closed', closed_at=now(), closed_by=$2
             WHERE thread_id=$1 AND state <> 'closed'
            RETURNING *
            """,
                thread_id,
                closed_by,
            )
        return dict(row) if row else None

    @staticmethod
    async def reopen(pool: asyncpg.Pool | None, *, thread_id: int) -> dict[str, Any] | None:
        """Reopen a previously-closed ticket (closed -> open).

        Returns the row on success. Returns None if the ticket does not exist,
        is not closed, or the reopen would violate the one-open-ticket-per-user
        rule (the partial-unique index raises -> caught -> None).
        """
        if pool is None:
            return None
        async with pool.acquire() as conn:
            try:
                row = await conn.fetchrow(
                    """
                UPDATE support_tickets
                   SET state='open', claimed_by=NULL, closed_at=NULL, closed_by=NULL
                 WHERE thread_id=$1 AND state='closed'
                RETURNING *
                """,
                    thread_id,
                )
            except asyncpg.UniqueViolationError:
                # User already has another open ticket -> cannot reopen this one.
                return None
        return dict(row) if row else None

    @staticmethod
    async def list_open(
        pool: asyncpg.Pool | None, *, guild_id: int, limit: int = 25
    ) -> list[dict[str, Any]]:
        """Open + claimed tickets for the guild, newest first."""
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM support_tickets "
                "WHERE guild_id=$1 AND state <> 'closed' "
                "ORDER BY created_at DESC LIMIT $2",
                guild_id,
                limit,
            )
        return [dict(r) for r in rows]

    @staticmethod
    async def close_by_thread_silent(
        pool: asyncpg.Pool | None, *, thread_id: int, closed_by: int
    ) -> dict[str, Any] | None:
        """Mark a ticket closed because its thread vanished (manual delete /
        Discord cleanup). Same effect as :meth:`close` but intended for the
        on_thread_delete path; returns the row that was closed (or None)."""
        return await TicketQueries.close(pool, thread_id=thread_id, closed_by=closed_by)

    @staticmethod
    async def add_message(
        pool: asyncpg.Pool | None,
        *,
        ticket_id: int,
        author_id: int,
        content: str | None,
        kind: str = "message",
    ) -> None:
        """Append a transcript / audit entry for a ticket (best-effort)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO support_ticket_messages(ticket_id, author_id, kind, content) "
                "VALUES ($1, $2, $3, $4)",
                ticket_id,
                author_id,
                kind,
                content,
            )

    # ------------------------------------------------------------------ #
    # Transcript archiving (on_message) — see bot/utils/ticket_transcript.py
    # ------------------------------------------------------------------ #

    @staticmethod
    async def open_thread_map(
        pool: asyncpg.Pool | None, *, guild_id: int | None = None
    ) -> dict[int, int]:
        """
        ``thread_id -> ticket_id`` for every ticket that is not closed.

        This is what makes the ``on_message`` listener affordable: it runs on
        every message on a ~3000-member server, and "is this a ticket?" has to
        be answered from memory. The map is loaded once at startup and kept in
        sync by the open/close/reopen handlers, so the listener issues **no**
        SELECT at all — only an INSERT once it already knows it has a hit.

        Closed tickets are deliberately absent: their threads are archived and
        locked, so nothing can be written into them anyway.
        """
        if pool is None:
            return {}
        sql = "SELECT id, thread_id FROM support_tickets WHERE state <> 'closed'"
        args: list[Any] = []
        if guild_id is not None:
            sql += " AND guild_id = $1"
            args.append(guild_id)
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        return {int(r["thread_id"]): int(r["id"]) for r in rows}

    @staticmethod
    async def tickets_missing_notice(
        pool: asyncpg.Pool | None, *, guild_id: int | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """
        Open tickets that have never been told their conversation is archived.

        The absence of a ``kind='notice'`` row IS the idempotency flag, so the
        one-off sweep can run on every boot without spamming a thread twice.
        """
        if pool is None:
            return []
        sql = """
        SELECT t.id, t.thread_id, t.opener_id
          FROM support_tickets t
         WHERE t.state <> 'closed'
           AND NOT EXISTS (
                 SELECT 1 FROM support_ticket_messages m
                  WHERE m.ticket_id = t.id AND m.kind = 'notice')
        """
        args: list[Any] = []
        if guild_id is not None:
            args.append(guild_id)
            sql += f" AND t.guild_id = ${len(args)}"
        args.append(limit)
        sql += f" ORDER BY t.created_at ASC LIMIT ${len(args)}"
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, *args)
        return [dict(r) for r in rows]

    @staticmethod
    async def message_kinds(pool: asyncpg.Pool | None, ticket_id: int) -> set[str]:
        """Distinct ``kind`` values recorded for a ticket (for idempotency checks)."""
        if pool is None:
            return set()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT DISTINCT kind FROM support_ticket_messages WHERE ticket_id=$1",
                ticket_id,
            )
        return {str(r["kind"]) for r in rows}

    @staticmethod
    async def purge_old_messages(
        pool: asyncpg.Pool | None, *, retention_days: int, tombstone: str
    ) -> int:
        """
        Delete the transcript of tickets closed more than ``retention_days`` ago.

        A support conversation is personal data — a student describing what went
        wrong, sometimes with a screenshot of their own timetable. Keeping it
        forever has no purpose once the ticket is long closed, so the content
        goes and the ticket row (who, when, subject, state) stays.

        One tombstone row (``kind='purged'``) is left behind per ticket, because
        a purged transcript and a ticket from before archiving existed would
        otherwise look identical: both empty. Re-running is safe — rows of kind
        ``purged`` are never deleted and never inserted twice.

        Returns the number of tickets whose transcript was purged.
        """
        if pool is None:
            return 0
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
            WITH stale AS (
                SELECT t.id
                  FROM support_tickets t
                 WHERE t.state = 'closed'
                   AND t.closed_at IS NOT NULL
                   AND t.closed_at < now() - make_interval(days => $1::int)
                   AND EXISTS (SELECT 1 FROM support_ticket_messages m
                                WHERE m.ticket_id = t.id AND m.kind <> 'purged')
            ),
            del AS (
                DELETE FROM support_ticket_messages m
                 USING stale s
                 WHERE m.ticket_id = s.id AND m.kind <> 'purged'
                RETURNING m.ticket_id
            )
            INSERT INTO support_ticket_messages(ticket_id, author_id, kind, content)
            SELECT DISTINCT d.ticket_id, 0, 'purged', $2
              FROM del d
             WHERE NOT EXISTS (SELECT 1 FROM support_ticket_messages p
                                WHERE p.ticket_id = d.ticket_id AND p.kind = 'purged')
            RETURNING ticket_id
            """,
                int(retention_days),
                tombstone,
            )
        return len(rows)
