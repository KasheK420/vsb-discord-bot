"""
Unit tests for the ticket channel's permission preflight (bot.cogs.ticket_cog).

Background: a ticket is a private thread inside the panel's channel, so it
inherits that channel's overwrites. On 2026-07-27 the live channel denied
SEND_MESSAGES_IN_THREADS to the Student role and did not grant view_channel to
the staff roles. The result was silent and total — members opened tickets and
could not write in them, staff never saw the channel, and nothing failed loudly
enough to appear in a log, because from the bot's point of view every call
succeeded.

These tests pin each of those failure modes to a specific, named complaint.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ticket_permissions.py -v
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.ticket_cog import diagnose_permissions  # noqa: E402


def _perms(**overrides):
    """Everything correct unless a test says otherwise."""
    base = {
        "bot_can_create_private_threads": True,
        "bot_can_send_in_threads": True,
        "bot_can_manage_threads": True,
        "opener_can_view": True,
        "opener_can_send_in_threads": True,
        "opener_can_attach": True,
        "staff_can_view": True,
        "staff_can_send_in_threads": True,
    }
    base.update(overrides)
    return diagnose_permissions(**base)


def test_healthy_channel_reports_nothing():
    assert _perms() == []


# --------------------------------------------------------------------------- #
# The two failures that actually happened
# --------------------------------------------------------------------------- #


def test_opener_cannot_reply_is_reported():
    """The exact production bug: ticket opens, opener is mute inside it."""
    problems = _perms(opener_can_send_in_threads=False)
    assert len(problems) == 1
    assert "SEND_MESSAGES_IN_THREADS" in problems[0]
    assert "němý" in problems[0]


def test_staff_cannot_see_channel_is_reported():
    problems = _perms(staff_can_view=False)
    assert len(problems) == 1
    assert "Tým" in problems[0]


def test_both_real_failures_reported_together():
    """They co-occurred, and fixing only one leaves tickets still broken."""
    problems = _perms(opener_can_send_in_threads=False, staff_can_view=False)
    assert len(problems) == 2


# --------------------------------------------------------------------------- #
# Everything else the preflight guards
# --------------------------------------------------------------------------- #


def test_bot_cannot_create_threads_is_reported_first():
    """Most severe: nothing works at all, so it must lead."""
    problems = _perms(
        bot_can_create_private_threads=False,
        opener_can_send_in_threads=False,
        staff_can_view=False,
    )
    assert "privátní vlákna" in problems[0]


def test_bot_cannot_send_in_threads_is_reported():
    assert any("prázdný" in p for p in _perms(bot_can_send_in_threads=False))


def test_bot_cannot_manage_threads_is_reported():
    assert any(
        "zavírání" in p.lower() or "spravovat" in p for p in _perms(bot_can_manage_threads=False)
    )


def test_opener_cannot_see_channel_is_reported():
    assert any("nevidí" in p for p in _perms(opener_can_view=False))


def test_opener_cannot_attach_is_reported():
    """Support without screenshots is support with one hand tied."""
    assert any("přikládat" in p for p in _perms(opener_can_attach=False))


def test_staff_cannot_reply_is_reported():
    assert any("odpovědět" in p for p in _perms(staff_can_send_in_threads=False))


def test_every_problem_is_a_nonempty_sentence():
    """These go straight into a Discord embed, so they must read as prose."""
    problems = _perms(
        bot_can_create_private_threads=False,
        bot_can_send_in_threads=False,
        bot_can_manage_threads=False,
        opener_can_view=False,
        opener_can_send_in_threads=False,
        opener_can_attach=False,
        staff_can_view=False,
        staff_can_send_in_threads=False,
    )
    assert len(problems) == 8
    for p in problems:
        assert p.strip()
        assert p.endswith("."), p
        assert len(p) <= 1024, p  # Discord embed field limit
