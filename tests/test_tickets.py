"""
Unit tests for the pure (Discord/DB-free) building blocks of the support-ticket
system in bot.database.queries.ticket_queries:

  * is_valid_state — state recognition,
  * can_transition — the open -> claimed -> closed state machine (closing terminal),
  * is_active_state — what counts as "still open",
  * is_staff — role-based staff check (sentinel 0 ignored),
  * can_open_new_ticket — the one-open-ticket-per-user limit.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_tickets.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.database.queries.ticket_queries import (  # noqa: E402
    MAX_OPEN_TICKETS_PER_USER,
    STATE_CLAIMED,
    STATE_CLOSED,
    STATE_OPEN,
    can_open_new_ticket,
    can_transition,
    is_active_state,
    is_staff,
    is_valid_state,
)

# --------------------------------------------------------------------------- #
# is_valid_state
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("state", [STATE_OPEN, STATE_CLAIMED, STATE_CLOSED])
def test_is_valid_state_accepts_known(state):
    assert is_valid_state(state) is True


@pytest.mark.parametrize("state", ["", "OPEN", "pending", None, 1, object()])
def test_is_valid_state_rejects_unknown(state):
    assert is_valid_state(state) is False


# --------------------------------------------------------------------------- #
# can_transition (state machine)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "current,target",
    [
        (STATE_OPEN, STATE_CLAIMED),
        (STATE_OPEN, STATE_CLOSED),
        (STATE_CLAIMED, STATE_CLOSED),
        (STATE_CLOSED, STATE_OPEN),  # staff may REOPEN a closed ticket
    ],
)
def test_can_transition_allowed(current, target):
    assert can_transition(current, target) is True


@pytest.mark.parametrize(
    "current,target",
    [
        (STATE_CLOSED, STATE_CLAIMED),  # reopen goes to 'open', not straight to claimed
        (STATE_CLAIMED, STATE_OPEN),  # cannot un-claim back to open
        (STATE_OPEN, STATE_OPEN),  # no-op is not a transition
        (STATE_CLAIMED, STATE_CLAIMED),
        (STATE_CLOSED, STATE_CLOSED),
    ],
)
def test_can_transition_disallowed(current, target):
    assert can_transition(current, target) is False


def test_reopen_then_close_cycle():
    # A full lifecycle: open -> closed -> reopen(open) -> closed again.
    assert can_transition(STATE_OPEN, STATE_CLOSED) is True
    assert can_transition(STATE_CLOSED, STATE_OPEN) is True
    assert can_transition(STATE_OPEN, STATE_CLOSED) is True


@pytest.mark.parametrize(
    "current,target",
    [
        ("bogus", STATE_CLOSED),
        (STATE_OPEN, "bogus"),
        (None, STATE_OPEN),
        (STATE_OPEN, None),
    ],
)
def test_can_transition_invalid_states(current, target):
    assert can_transition(current, target) is False


# --------------------------------------------------------------------------- #
# is_active_state
# --------------------------------------------------------------------------- #


def test_is_active_state():
    assert is_active_state(STATE_OPEN) is True
    assert is_active_state(STATE_CLAIMED) is True
    assert is_active_state(STATE_CLOSED) is False
    assert is_active_state("bogus") is False
    assert is_active_state(None) is False


# --------------------------------------------------------------------------- #
# is_staff
# --------------------------------------------------------------------------- #


def test_is_staff_true_when_role_overlaps():
    assert is_staff([100, 200, 300], [300, 999]) is True


def test_is_staff_false_when_no_overlap():
    assert is_staff([100, 200], [300, 400]) is False


def test_is_staff_ignores_zero_sentinel():
    # 0 is the "unset" config sentinel and must never grant staff.
    assert is_staff([0], [0]) is False
    assert is_staff([0, 0], [0]) is False


def test_is_staff_false_when_no_staff_roles_configured():
    assert is_staff([1, 2, 3], []) is False
    assert is_staff([1, 2, 3], [0, 0]) is False


def test_is_staff_false_for_empty_member_roles():
    assert is_staff([], [100, 200]) is False


def test_is_staff_accepts_string_ids():
    # config / DB may hand us stringy ids; they should still compare correctly.
    assert is_staff(["100", "200"], ["200"]) is True


# --------------------------------------------------------------------------- #
# can_open_new_ticket (one-open-ticket-per-user limit)
# --------------------------------------------------------------------------- #


def test_can_open_new_ticket_under_limit():
    assert can_open_new_ticket(0) is True


def test_can_open_new_ticket_at_limit():
    assert can_open_new_ticket(MAX_OPEN_TICKETS_PER_USER) is False
    assert can_open_new_ticket(1) is False  # default limit is 1


def test_can_open_new_ticket_over_limit():
    assert can_open_new_ticket(5) is False


def test_can_open_new_ticket_custom_limit():
    assert can_open_new_ticket(2, limit=3) is True
    assert can_open_new_ticket(3, limit=3) is False


def test_can_open_new_ticket_bad_input_is_safe():
    assert can_open_new_ticket(None) is False  # type: ignore[arg-type]
    assert can_open_new_ticket("x") is False  # type: ignore[arg-type]


def test_default_limit_is_one():
    assert MAX_OPEN_TICKETS_PER_USER == 1


# --------------------------------------------------------------------------- #
# Server-vs-user split. /ticket close may be used by the ticket's opener, so
# /ticket must NOT be Discord default-permission gated. Staff subcommands
# (panel/reopen/list) live in the sibling /ticket-admin group, which is gated;
# each staff path still checks _member_is_staff in-handler as well.
# --------------------------------------------------------------------------- #


def test_ticket_group_is_user_facing_and_not_default_permission_gated():
    from discord import app_commands

    from bot.cogs.ticket_cog import TicketCog

    grp = TicketCog.group
    assert isinstance(grp, app_commands.Group)
    assert grp.default_permissions is None
    assert [c.name for c in grp.commands] == ["close"]


def test_ticket_admin_group_is_default_permission_gated():
    from discord import app_commands

    from bot.cogs.ticket_cog import TicketCog

    grp = TicketCog.admin_group
    assert isinstance(grp, app_commands.Group)
    assert grp.name == "ticket-admin"
    assert grp.default_permissions is not None
    assert grp.default_permissions.manage_messages is True
    assert {c.name for c in grp.commands} == {"panel", "reopen", "list"}
