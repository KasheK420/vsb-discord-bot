"""Single recording path for moderation actions (2026-11-07)."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot.cogs.hall_of_shame_cog import audit_entry_kind
from bot.services import shame_service
from bot.services.shame_service import kind_for_moderation_action, record_action


@pytest.mark.parametrize(
    "action,kind",
    [
        ("dm_warning", "warn"),
        ("timeout:600", "timeout"),
        ("kick", "kick"),
        ("ban", "ban"),
        ("review_only", None),
        ("none", None),
    ],
)
def test_only_real_actions_count_as_offences(action, kind):
    assert kind_for_moderation_action(action) == kind


def _entry(action, until=None):
    return SimpleNamespace(action=action, after=SimpleNamespace(timed_out_until=until))


def test_audit_entries_map_to_kinds():
    now = discord.utils.utcnow()
    assert audit_entry_kind(_entry(discord.AuditLogAction.ban)) == "ban"
    assert audit_entry_kind(_entry(discord.AuditLogAction.kick)) == "kick"
    assert audit_entry_kind(_entry(discord.AuditLogAction.automod_timeout_member)) == "timeout"
    assert (
        audit_entry_kind(_entry(discord.AuditLogAction.member_update, now + timedelta(hours=1)))
        == "timeout"
    )
    # Removing a timeout is not an offence.
    assert audit_entry_kind(_entry(discord.AuditLogAction.member_update, None)) is None
    assert audit_entry_kind(_entry(discord.AuditLogAction.channel_create)) is None


@pytest.mark.asyncio
async def test_record_action_stores_and_reports_once(monkeypatch):
    from bot.database.database_service import database_service
    from bot.database.queries.shame_queries import ShameQueries

    monkeypatch.setattr(database_service, "pool", object())
    add_event = AsyncMock()
    monkeypatch.setattr(ShameQueries, "add_event", add_event)
    reporter = SimpleNamespace(report=AsyncMock(return_value=True))
    monkeypatch.setattr(shame_service, "get_shame_reporter", lambda: reporter)
    bot = SimpleNamespace(get_user=lambda uid: None)

    assert await record_action(bot, user=42, kind="ban", reason="spam", moderator=7)
    add_event.assert_awaited_once()
    assert add_event.call_args.kwargs["moderator_id"] == 7
    event = reporter.report.call_args.args[0]
    assert event.actor.id == 42 and event.moderator.mention == "<@7>"

    reporter.report.reset_mock()
    await record_action(bot, user=42, kind="timeout", reason="x", report=False)
    reporter.report.assert_not_awaited()
    assert not await record_action(bot, user=42, kind="nonsense")
