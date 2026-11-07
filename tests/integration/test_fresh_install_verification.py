"""End-to-end: a fresh, empty database can run the whole verification write path.

Before ``CoreSchemaQueries`` existed, ``users`` / ``discord_profiles`` /
``verification_audit`` / ``cas_attributes_history`` / ``discord_user_stats``
were never created by the code, so a new install could not verify anyone.
This test boots the schema exactly like the bot does at startup and then
performs every write a successful CAS verification makes.
"""

from __future__ import annotations

import pytest

from bot.database.models.discord_profile import DiscordProfile
from bot.database.models.user import User
from bot.database.queries.cas_attributes_history_queries import CASAttributesHistoryQueries
from bot.database.queries.core_schema_queries import CoreSchemaQueries
from bot.database.queries.discord_profile_queries import DiscordProfileQueries
from bot.database.queries.discord_stats_queries import DiscordStatsQueries
from bot.database.queries.user_queries import UserQueries
from bot.database.queries.verification_audit_queries import VerificationAuditQueries

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

DISCORD_ID = 286560250578000001


async def test_verification_write_path_on_an_empty_database(pg_pool, clean_db):
    # Startup runs this on every boot; twice proves it is idempotent.
    await CoreSchemaQueries.ensure_schema(pg_pool)
    await CoreSchemaQueries.ensure_schema(pg_pool)

    await DiscordProfileQueries(pg_pool).upsert(
        DiscordProfile(discord_id=DISCORD_ID, username="student")
    )
    await DiscordStatsQueries(pg_pool).ensure_row(DISCORD_ID)

    users = UserQueries(pg_pool)
    await users.upsert_user(
        User(
            id=DISCORD_ID,
            login="abc0123",
            activity=1,
            type=0,
            verification="cas",
            real_name="Test Student",
            attributes={"uid": "abc0123", "eduPersonAffiliation": ["student"]},
        )
    )
    snapshot_id = await CASAttributesHistoryQueries(pg_pool).insert_snapshot(
        DISCORD_ID, "abc0123", {"uid": "abc0123"}
    )
    audit_id = await VerificationAuditQueries(pg_pool).insert(
        discord_id=DISCORD_ID,
        login="abc0123",
        cas_username="abc0123",
        state_plaintext="state",
        ticket_plaintext="ST-1",
        result="success",
    )

    stored = await users.get_user_by_login("abc0123")
    assert stored is not None and stored.id == DISCORD_ID and stored.activity == 1
    assert snapshot_id > 0 and audit_id > 0
    audits = await VerificationAuditQueries(pg_pool).recent_for_user(DISCORD_ID)
    # Only hashes of the CAS state/ticket are stored, never the plaintext.
    assert audits and audits[0].state_sha256 != "state"


async def test_core_schema_coexists_with_every_other_module(pg_pool, clean_db):
    from tests.integration.test_ensure_schema_idempotence import DISCOVERED

    assert any(label.startswith("core_schema_queries:") for label, _ in DISCOVERED)
    for _label, cls in DISCOVERED:
        await cls.ensure_schema(pg_pool)
    await CoreSchemaQueries.ensure_schema(pg_pool)
