"""
Unit tests for the web -> bot control channel
(docs/2026-07-28-kontrakt-ovladani.md):

  * ``bot.utils.bot_actions``   — payload trimming, the refused/failed split,
                                  the audit reason format, the pre-flight
                                  guards the contract promises;
  * ``bot.utils.nudge``         — the wake-up signal and its "a lost nudge is
                                  harmless" semantics;
  * ``bot.database.queries.bot_actions_queries`` — pool-less safety + decoding;
  * ``bot.cogs.bot_actions_cog``— per-kind execution, idempotence, and a loop
                                  that closes every row exactly once;
  * ``bot.utils.webserver``     — authorisation and the origin guard for
                                  ``POST /internal/nudge`` on a server that is
                                  publicly reachable.

This queue can ban people on a 3000-member server, so every refusal path is
asserted here rather than discovered in production.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_bot_actions.py -v
"""

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import discord  # noqa: E402
from multidict import CIMultiDict  # noqa: E402

import bot.utils.webserver as webserver  # noqa: E402
from bot.cogs.bot_actions_cog import BotActionsCog, _is_timed_out  # noqa: E402
from bot.database.queries.bot_actions_queries import (  # noqa: E402
    VALID_STATUS,
    BotActionsQueries,
    _decode,
)
from bot.utils.bot_actions import (  # noqa: E402
    ADMIN_KINDS,
    AUDIT_REASON_LIMIT,
    DRY_RUN_EXEMPT_KINDS,
    KIND_SET,
    KIND_SPECS,
    KINDS,
    MODERATOR_KINDS,
    WEB_LOG_SERVICE,
    audit_reason,
    clamp_int,
    classify_http_status,
    coerce_snowflake,
    done,
    failed,
    hierarchy_refusal,
    noop,
    parse_channel_id,
    parse_delete_days,
    parse_hours,
    parse_ip,
    parse_minutes,
    parse_note,
    parse_role_id,
    precheck,
    refused,
    requires_target,
    result_summary,
    target_label,
    web_log_entry,
    web_log_level,
)
from bot.utils.nudge import (  # noqa: E402
    NUDGE_TARGETS,
    normalize_target,
    nudge,
    nudge_stats,
    reset_nudges,
    wait_for_nudge,
)
from bot.utils.webserver import (  # noqa: E402
    OAuthWebServer,
    authorize_internal,
    internal_token,
    is_internal_peer,
    looks_proxied,
    parse_nudge_body,
)

BOT_ID = 111
ACTOR_ID = 222
TARGET_ID = 333


# --------------------------------------------------------------------------- #
# Catalogue
# --------------------------------------------------------------------------- #
def test_catalogue_has_exactly_the_fourteen_contract_kinds():
    assert set(KINDS) == {
        "timeout",
        "untimeout",
        "kick",
        "ban",
        "unban",
        "role_add",
        "role_remove",
        "message_delete",
        "warning_reset",
        "honeypot_reset",
        "ip_ban",
        "ip_unban",
        "reload_config",
        "resync_panels",
    }
    assert len(KINDS) == 14


def test_scopes_match_the_contract_authorisation_table():
    assert set(MODERATOR_KINDS) == {
        "timeout",
        "untimeout",
        "warning_reset",
        "honeypot_reset",
        "message_delete",
        "ip_ban",
        "ip_unban",
    }
    assert set(ADMIN_KINDS) == {
        "kick",
        "ban",
        "unban",
        "role_add",
        "role_remove",
        "reload_config",
        "resync_panels",
    }
    assert MODERATOR_KINDS | ADMIN_KINDS == KIND_SET


def test_target_requirements_match_the_catalogue():
    assert requires_target("timeout") is True
    assert requires_target("message_delete") is True
    assert requires_target("ip_ban") is False
    assert requires_target("reload_config") is False
    assert KIND_SPECS["message_delete"].target == "message"


def test_every_kind_has_a_handler_on_the_cog():
    for kind in KINDS:
        assert hasattr(BotActionsCog, f"_do_{kind}"), kind


# --------------------------------------------------------------------------- #
# clamp_int / coerce_snowflake
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "value,expected",
    [(5, 5), (0, 1), (-40, 1), (10**9, 100), ("7", 7), (" 12 ", 12), (3.9, 3)],
)
def test_clamp_int_trims_into_range(value, expected):
    assert clamp_int(value, 1, 100, default=50) == expected


def test_clamp_int_falls_back_to_default_for_garbage():
    assert clamp_int("nonsense", 1, 100, default=50) == 50
    assert clamp_int(None, 1, 100, default=50) == 50
    assert clamp_int({}, 1, 100, default=50) == 50
    assert clamp_int(float("nan"), 1, 100, default=50) == 50


def test_clamp_int_without_default_falls_back_to_the_lower_bound():
    assert clamp_int("x", 3, 9) == 3


def test_clamp_int_rejects_bool_because_it_is_not_a_number():
    # bool is an int subclass; "minutes: true" must not silently mean 1 minute.
    assert clamp_int(True, 1, 100, default=50) == 50
    assert clamp_int(False, 1, 100, default=50) == 50


def test_clamp_int_accepts_a_numeric_string_with_a_decimal_point():
    assert clamp_int("12.7", 1, 100, default=50) == 12


@pytest.mark.parametrize(
    "value,expected",
    [
        (123, 123),
        ("123", 123),
        (" 123 ", 123),
        (0, None),
        (-1, None),
        ("abc", None),
        (None, None),
        (True, None),
        (12.0, 12),
        (12.5, None),
    ],
)
def test_coerce_snowflake(value, expected):
    assert coerce_snowflake(value) == expected


# --------------------------------------------------------------------------- #
# Payload parsing / trimming (contract rule 4)
# --------------------------------------------------------------------------- #
def test_minutes_are_trimmed_to_discords_28_day_ceiling():
    assert parse_minutes({"minutes": 999999}) == 40320
    assert parse_minutes({"minutes": 0}) == 1
    assert parse_minutes({"minutes": -5}) == 1
    assert parse_minutes({"minutes": 60}) == 60


def test_missing_minutes_produce_a_sane_default_not_an_error():
    assert parse_minutes({}) == 10
    assert parse_minutes(None) == 10
    assert parse_minutes({"minutes": "??"}) == 10


def test_delete_days_are_trimmed_to_zero_to_seven():
    assert parse_delete_days({"delete_days": 99}) == 7
    assert parse_delete_days({"delete_days": -3}) == 0
    assert parse_delete_days({}) == 0
    assert parse_delete_days({"delete_days": "3"}) == 3


def test_hours_none_and_missing_both_mean_permanent():
    assert parse_hours({}) is None
    assert parse_hours({"hours": None}) is None
    assert parse_hours({"hours": "  "}) is None


def test_hours_are_trimmed_to_one_year():
    assert parse_hours({"hours": 99999}) == 8760
    assert parse_hours({"hours": 0}) == 1
    assert parse_hours({"hours": 24}) == 24
    # Garbage becomes the default rather than an accidental permanent ban.
    assert parse_hours({"hours": "forever"}) == 24


def test_role_and_channel_ids_accept_strings():
    assert parse_role_id({"role_id": "895558055767457822"}) == 895558055767457822
    assert parse_role_id({"role_id": "not-an-id"}) is None
    assert parse_role_id({}) is None
    assert parse_channel_id({"channel_id": 691419856632938556}) == 691419856632938556


def test_ip_is_canonicalised_and_garbage_is_rejected():
    assert parse_ip({"ip": " 1.2.3.4 "}) == "1.2.3.4"
    assert parse_ip({"ip": "2001:DB8::1"}) == "2001:db8::1"
    assert parse_ip({"ip": "1.2.3.0/24"}) == "1.2.3.0/24"
    assert parse_ip({"ip": "banana"}) is None
    assert parse_ip({}) is None


def test_note_falls_back_to_the_rows_reason():
    assert parse_note({"note": "skener"}, "web: x (y)") == "skener"
    assert parse_note({"note": "   "}, "web: x (y)") == "web: x (y)"
    assert parse_note({}, "web: x (y)") == "web: x (y)"


# --------------------------------------------------------------------------- #
# Audit reason (contract rule 5)
# --------------------------------------------------------------------------- #
def test_audit_reason_has_the_contract_shape():
    assert audit_reason("spam v #general", "Ka$heK") == "web: spam v #general (Ka$heK)"


def test_audit_reason_survives_a_missing_reason_or_name():
    assert audit_reason("", "") == "web: bez důvodu (neznámý)"
    assert audit_reason(None, None) == "web: bez důvodu (neznámý)"


def test_audit_reason_is_always_one_line():
    # It travels in an HTTP header; a newline would break the request outright.
    built = audit_reason("prvni\nradek\r\tdruhy", "Jan\nNovák")
    assert "\n" not in built and "\r" not in built and "\t" not in built
    assert built == "web: prvni radek druhy (Jan Novák)"


def test_audit_reason_truncates_the_reason_and_keeps_the_requester():
    built = audit_reason("x" * 5000, "Ka$heK")
    assert len(built) <= AUDIT_REASON_LIMIT
    assert built.startswith("web: ")
    assert built.endswith("(Ka$heK)")
    assert "…" in built


def test_audit_reason_truncates_an_absurd_name_rather_than_overflowing():
    built = audit_reason("důvod", "N" * 5000)
    assert len(built) <= AUDIT_REASON_LIMIT


# --------------------------------------------------------------------------- #
# refused vs failed classification
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 422])
def test_client_side_statuses_are_a_refusal_not_a_fault(status):
    assert classify_http_status(status) == "refused"


@pytest.mark.parametrize("status", [429, 500, 502, 503, None, "x"])
def test_throttling_and_outages_are_failures(status):
    # 429/5xx say nothing about the request being wrong, so the row must be
    # red (failed), not amber (refused) — otherwise an outage looks like policy.
    assert classify_http_status(status) == "failed"


def test_outcome_constructors():
    assert done(a=1).status == "done"
    assert done(a=1).ok is True
    assert refused("ne").status == "refused"
    assert refused("ne").ok is False
    assert failed("bum").status == "failed"
    assert noop().result == {"noop": True}
    assert noop(reason="už je").result == {"noop": True, "reason": "už je"}
    assert noop().status == "done"  # idempotence is SUCCESS, not an error


def test_outcome_error_text_is_capped():
    assert len(failed("x" * 9000).error) == 1000


# --------------------------------------------------------------------------- #
# precheck — the guards the contract says the bot enforces itself
# --------------------------------------------------------------------------- #
def _precheck(kind, **over):
    kwargs = {
        "target_id": TARGET_ID,
        "requested_by": ACTOR_ID,
        "bot_id": BOT_ID,
        "dry_run": False,
    }
    kwargs.update(over)
    return precheck(kind, **kwargs)


def test_unknown_kind_is_refused_with_an_explanation():
    out = _precheck("selfdestruct")
    assert out.status == "refused"
    assert "Neznámý druh akce" in out.error
    assert out.result["unknown_kind"] is True


@pytest.mark.parametrize("kind", [None, "", 42, "  "])
def test_a_missing_or_nonsense_kind_never_raises(kind):
    assert _precheck(kind).status == "refused"


def test_kind_is_matched_case_insensitively():
    assert _precheck("TIMEOUT") is None


def test_a_kind_needing_a_target_is_refused_without_one():
    out = _precheck("timeout", target_id=None)
    assert out.status == "refused"
    assert "target_id" in out.error


def test_targetless_kinds_do_not_need_a_target():
    for kind in ("ip_ban", "ip_unban", "reload_config", "resync_panels"):
        assert _precheck(kind, target_id=None) is None


def test_never_on_yourself():
    out = _precheck("ban", target_id=ACTOR_ID)
    assert out.status == "refused"
    assert "sám na sobě" in out.error


def test_never_on_the_bot():
    out = _precheck("kick", target_id=BOT_ID)
    assert out.status == "refused"
    assert "bot" in out.error.lower()


def test_shadow_mode_refuses_instead_of_pretending_to_succeed():
    out = _precheck("ban", dry_run=True)
    assert out.status == "refused"
    assert out.result["dry_run"] is True
    assert "zkušebním režimu" in out.error


@pytest.mark.parametrize("kind", sorted(DRY_RUN_EXEMPT_KINDS))
def test_shadow_mode_still_allows_the_two_harmless_maintenance_kinds(kind):
    # Refusing these would make shadow mode self-defeating: tuning the config
    # is exactly what shadow mode is for, and neither touches a member.
    assert _precheck(kind, target_id=None, dry_run=True) is None


def test_a_nonsense_row_is_reported_as_nonsense_even_in_shadow_mode():
    out = _precheck("nope", dry_run=True)
    assert "Neznámý druh akce" in out.error


def test_valid_row_passes_precheck():
    assert _precheck("timeout") is None


# --------------------------------------------------------------------------- #
# Role hierarchy (contract rule 1)
# --------------------------------------------------------------------------- #
def test_a_target_above_or_level_with_the_bot_is_refused():
    assert hierarchy_refusal(target_top_role=10, bot_top_role=5) is not None
    assert hierarchy_refusal(target_top_role=5, bot_top_role=5) is not None


def test_a_target_below_the_bot_is_allowed():
    assert hierarchy_refusal(target_top_role=4, bot_top_role=5) is None


def test_unknown_positions_do_not_block_the_action():
    assert hierarchy_refusal(target_top_role=None, bot_top_role=5) is None
    assert hierarchy_refusal(target_top_role=4, bot_top_role=None) is None


# --------------------------------------------------------------------------- #
# Nudge
# --------------------------------------------------------------------------- #
def test_normalize_target_accepts_only_the_three_contract_targets():
    assert normalize_target("actions") == "actions"
    assert normalize_target(" Panels ") == "panels"
    assert normalize_target("config") == "config"
    assert normalize_target("everything") is None
    assert normalize_target(None) is None
    assert normalize_target(42) is None
    assert set(NUDGE_TARGETS) == {"actions", "panels", "config"}


def test_a_nudge_wakes_the_waiter_early():
    reset_nudges()

    async def scenario():
        nudge("actions")
        # The event is already set, so a long timeout must return immediately.
        return await wait_for_nudge("actions", 30)

    assert asyncio.run(scenario()) is True


def test_wait_times_out_without_a_nudge():
    reset_nudges()

    async def scenario():
        return await wait_for_nudge("actions", 0.01)

    assert asyncio.run(scenario()) is False


def test_repeated_nudges_collapse_into_one_extra_pass():
    reset_nudges()

    async def scenario():
        for _ in range(10):
            nudge("panels")
        first = await wait_for_nudge("panels", 30)
        second = await wait_for_nudge("panels", 0.01)
        return first, second

    assert asyncio.run(scenario()) == (True, False)


def test_an_unknown_target_is_refused_rather_than_silently_dropped():
    reset_nudges()
    assert nudge("actions") is True
    assert nudge("nonsense") is False
    assert nudge(None) is False
    assert nudge_stats()["actions"] == 1


def test_waiting_on_an_unknown_target_still_sleeps():
    reset_nudges()

    async def scenario():
        return await wait_for_nudge("nonsense", 0.01)

    assert asyncio.run(scenario()) is False


def test_nudge_wait_propagates_cancellation_so_loops_can_stop():
    reset_nudges()

    async def scenario():
        task = asyncio.create_task(wait_for_nudge("config", 30))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# Queries — pool-less safety and decoding
# --------------------------------------------------------------------------- #
def test_valid_status_matches_the_ddl_check_constraint():
    assert VALID_STATUS == ("pending", "done", "failed", "refused")


def test_every_query_is_a_no_op_without_a_pool():
    run = asyncio.run
    assert run(BotActionsQueries.ensure_schema(None)) is None
    assert run(BotActionsQueries.enqueue(None, requested_by=1, kind="ban", reason="r")) is None
    assert run(BotActionsQueries.fetch_pending(None)) == []
    assert run(BotActionsQueries.mark_started(None, 1)) is None
    assert run(BotActionsQueries.finish(None, 1, status="done")) is None
    assert run(BotActionsQueries.fail_stale_pending(None)) == 0
    assert run(BotActionsQueries.purge_old(None)) == 0
    assert run(BotActionsQueries.get(None, 1)) is None
    assert run(BotActionsQueries.counts(None)) == {}


def test_finish_refuses_to_reopen_a_row():
    with pytest.raises(ValueError):
        asyncio.run(BotActionsQueries.finish(None, 1, status="pending"))
    with pytest.raises(ValueError):
        asyncio.run(BotActionsQueries.finish(None, 1, status="banana"))


def test_decode_turns_json_text_into_dicts():
    row = _decode({"id": 1, "payload": '{"minutes": 5}', "result": '{"noop": true}'})
    assert row["payload"] == {"minutes": 5}
    assert row["result"] == {"noop": True}


def test_decode_never_lets_a_hand_written_row_explode_the_loop():
    row = _decode({"id": 1, "payload": "not json", "result": "[1,2,3]"})
    assert row["payload"] == {}
    assert row["result"] == {}
    row = _decode({"id": 1, "payload": None, "result": 7})
    assert row["payload"] == {} and row["result"] == {}


# --------------------------------------------------------------------------- #
# Cog fakes
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, status):
        self.status = status
        self.reason = "fake"


def _not_found():
    return discord.NotFound(_FakeResponse(404), "gone")


def _forbidden():
    return discord.Forbidden(_FakeResponse(403), "nope")


def _http(status):
    return discord.HTTPException(_FakeResponse(status), "boom")


class FakeRole:
    def __init__(self, role_id, name="Role", position=5, managed=False, default=False):
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = managed
        self._default = default

    def is_default(self):
        return self._default


class FakeMember:
    def __init__(self, user_id=TARGET_ID, top_position=1, roles=None, timed_out=False):
        self.id = user_id
        self.display_name = f"user{user_id}"
        self.top_role = FakeRole(9000, "top", position=top_position)
        self.roles = list(roles or [])
        self.timed_out_until = datetime.now(UTC) + timedelta(minutes=5) if timed_out else None
        self.calls = []

    def is_timed_out(self):
        return self.timed_out_until is not None

    async def timeout(self, until, reason=None):
        self.calls.append(("timeout", until, reason))
        self.timed_out_until = until

    async def kick(self, reason=None):
        self.calls.append(("kick", reason))

    async def add_roles(self, *roles, reason=None):
        self.calls.append(("add_roles", [r.id for r in roles], reason))
        self.roles.extend(roles)

    async def remove_roles(self, *roles, reason=None):
        self.calls.append(("remove_roles", [r.id for r in roles], reason))
        ids = {r.id for r in roles}
        self.roles = [r for r in self.roles if r.id not in ids]


class FakeGuild:
    def __init__(self, member=None, roles=None, bot_top=50, banned=()):
        self.id = 631124326522945546
        self.me = FakeMember(BOT_ID, top_position=bot_top)
        self._member = member
        self._roles = {r.id: r for r in (roles or [])}
        self._banned = set(banned)
        self.calls = []

    def get_member(self, user_id):
        return self._member if self._member and self._member.id == user_id else None

    async def fetch_member(self, user_id):
        if self._member and self._member.id == user_id:
            return self._member
        raise _not_found()

    def get_role(self, role_id):
        return self._roles.get(role_id)

    async def fetch_ban(self, user):
        if user.id not in self._banned:
            raise _not_found()
        return object()

    async def ban(self, user, reason=None, delete_message_days=0):
        self.calls.append(("ban", user.id, reason, delete_message_days))
        self._banned.add(user.id)

    async def unban(self, user, reason=None):
        if user.id not in self._banned:
            raise _not_found()
        self._banned.discard(user.id)
        self.calls.append(("unban", user.id, reason))


class FakeMessage:
    def __init__(self, message_id):
        self.id = message_id
        self.deleted = False

    async def delete(self):
        self.deleted = True


class FakeChannel(discord.abc.Messageable):
    def __init__(self, messages=None):
        self.messages = {m.id: m for m in (messages or [])}

    async def _get_channel(self):  # pragma: no cover - required by the ABC
        return self

    async def fetch_message(self, message_id):
        if message_id not in self.messages:
            raise _not_found()
        return self.messages[message_id]


class FakeBot:
    def __init__(self, guild=None, channel=None, cogs=None):
        self.user = FakeMember(BOT_ID)
        self.config = type("C", (), {"guild_id": 631124326522945546})()
        self.guilds = [guild] if guild else []
        self._guild = guild
        self._channel = channel
        self._cogs = cogs or {}

    def get_guild(self, _id):
        return self._guild

    def get_user(self, _id):
        return None

    def get_channel(self, _id):
        return self._channel

    async def fetch_channel(self, _id):
        if self._channel is None:
            raise _not_found()
        return self._channel

    def get_cog(self, name):
        return self._cogs.get(name)


def make_cog(guild=None, channel=None, cogs=None):
    cog = BotActionsCog.__new__(BotActionsCog)
    cog.bot = FakeBot(guild, channel, cogs)
    cog._task = None
    cog._last_cleanup = 0.0
    cog.processed = cog.refused_count = cog.failed_count = cog.stale_closed = 0
    return cog


def row(kind, **over):
    base = {
        "id": 1,
        "kind": kind,
        "target_id": TARGET_ID,
        "requested_by": ACTOR_ID,
        "payload": {},
        "reason": "test",
    }
    base.update(over)
    return base


def run_execute(cog, action_row):
    return asyncio.run(cog.execute(action_row))


# --------------------------------------------------------------------------- #
# Cog — guards
# --------------------------------------------------------------------------- #
def test_execute_refuses_an_unknown_kind_without_touching_discord():
    guild = FakeGuild(FakeMember())
    out = run_execute(make_cog(guild), row("teleport"))
    assert out.status == "refused"
    assert guild.calls == []


def test_execute_refuses_a_target_above_the_bot():
    member = FakeMember(top_position=99)
    out = run_execute(make_cog(FakeGuild(member, bot_top=50)), row("timeout"))
    assert out.status == "refused"
    assert "vyšší" in out.error
    assert member.calls == []


def test_execute_refuses_when_the_member_is_gone():
    out = run_execute(make_cog(FakeGuild(None)), row("kick"))
    assert out.status == "refused"
    assert "na serveru není" in out.error


def test_execute_fails_loudly_when_no_guild_is_visible():
    out = run_execute(make_cog(None), row("timeout"))
    assert out.status == "failed"
    assert "guild" in out.error


def test_execute_maps_forbidden_to_a_refusal(monkeypatch):
    member = FakeMember()

    async def boom(*a, **k):
        raise _forbidden()

    member.timeout = boom
    out = run_execute(make_cog(FakeGuild(member)), row("timeout"))
    assert out.status == "refused"
    assert "oprávnění" in out.error


def test_execute_maps_a_discord_outage_to_a_failure():
    member = FakeMember()

    async def boom(*a, **k):
        raise _http(503)

    member.timeout = boom
    out = run_execute(make_cog(FakeGuild(member)), row("timeout"))
    assert out.status == "failed"


def test_execute_maps_a_discord_400_to_a_refusal():
    member = FakeMember()

    async def boom(*a, **k):
        raise _http(400)

    member.timeout = boom
    out = run_execute(make_cog(FakeGuild(member)), row("timeout"))
    assert out.status == "refused"


# --------------------------------------------------------------------------- #
# Cog — per-kind behaviour
# --------------------------------------------------------------------------- #
def test_timeout_trims_the_duration_and_writes_the_web_audit_reason():
    member = FakeMember()
    out = run_execute(
        make_cog(FakeGuild(member)), row("timeout", payload={"minutes": 10**9}, reason="spam")
    )
    assert out.status == "done"
    assert out.result["minutes"] == 40320
    kind, _until, reason = member.calls[0]
    assert kind == "timeout"
    assert reason.startswith("web: spam (")


def test_untimeout_clears_an_active_timeout():
    member = FakeMember(timed_out=True)
    out = run_execute(make_cog(FakeGuild(member)), row("untimeout"))
    assert out.status == "done"
    assert out.result.get("noop") is None
    assert member.calls[0][0] == "timeout" and member.calls[0][1] is None


def test_untimeout_of_a_free_user_is_an_idempotent_success():
    member = FakeMember(timed_out=False)
    out = run_execute(make_cog(FakeGuild(member)), row("untimeout"))
    assert out.status == "done"
    assert out.result["noop"] is True
    assert member.calls == []


def test_kick_calls_discord_once():
    member = FakeMember()
    out = run_execute(make_cog(FakeGuild(member)), row("kick"))
    assert out.status == "done" and out.result["kicked"] is True
    assert member.calls[0][0] == "kick"


def test_ban_trims_delete_days_and_works_for_a_non_member():
    guild = FakeGuild(None)  # target already left the server
    out = run_execute(make_cog(guild), row("ban", payload={"delete_days": 99}))
    assert out.status == "done"
    assert out.result["delete_days"] == 7
    assert guild.calls[0][0] == "ban"


def test_ban_refuses_a_member_ranked_above_the_bot():
    """The only hierarchy guard a ban has is the `member is not None` branch.

    precheck() calls validate_mod_target with require_role_hierarchy=False, so
    those three lines in _do_ban are all that stops the web panel from banning a
    moderator or the server owner. Every other ban test uses FakeGuild(None)
    (target already left), which skips the branch entirely — this one takes it.
    """
    member = FakeMember(top_position=99)
    guild = FakeGuild(member, bot_top=50)
    out = run_execute(make_cog(guild), row("ban"))
    assert out.status == "refused"
    assert "vyšší" in out.error
    assert guild.calls == [], "no ban may reach Discord"
    assert TARGET_ID not in guild._banned


def test_ban_still_works_for_a_member_ranked_below_the_bot():
    """Counterpart: the guard must not refuse a legitimate ban of a member."""
    member = FakeMember(top_position=1)
    guild = FakeGuild(member, bot_top=50)
    out = run_execute(make_cog(guild), row("ban"))
    assert out.status == "done" and out.result["banned"] is True
    assert guild.calls[0][0] == "ban"


def test_banning_an_already_banned_user_is_an_idempotent_success():
    guild = FakeGuild(None, banned={TARGET_ID})
    out = run_execute(make_cog(guild), row("ban"))
    assert out.status == "done" and out.result["noop"] is True
    assert guild.calls == []


def test_unban_of_a_user_who_is_not_banned_is_an_idempotent_success():
    guild = FakeGuild(None)
    out = run_execute(make_cog(guild), row("unban"))
    assert out.status == "done"
    assert out.result["noop"] is True


def test_unban_removes_an_existing_ban():
    guild = FakeGuild(None, banned={TARGET_ID})
    out = run_execute(make_cog(guild), row("unban"))
    assert out.status == "done" and out.result["unbanned"] is True
    assert TARGET_ID not in guild._banned


def test_role_add_and_its_idempotent_repeat():
    role = FakeRole(777, "Hry", position=3)
    member = FakeMember()
    cog = make_cog(FakeGuild(member, roles=[role]))
    first = run_execute(cog, row("role_add", payload={"role_id": "777"}))
    assert first.status == "done" and first.result["role_id"] == "777"
    second = run_execute(cog, row("role_add", payload={"role_id": "777"}))
    assert second.status == "done" and second.result["noop"] is True


def test_role_remove_of_a_role_the_member_lacks_is_a_noop():
    role = FakeRole(777, position=3)
    member = FakeMember(roles=[])
    out = run_execute(
        make_cog(FakeGuild(member, roles=[role])), row("role_remove", payload={"role_id": 777})
    )
    assert out.status == "done" and out.result["noop"] is True
    assert member.calls == []


def test_role_remove_takes_the_role_away():
    role = FakeRole(777, position=3)
    member = FakeMember(roles=[role])
    out = run_execute(
        make_cog(FakeGuild(member, roles=[role])), row("role_remove", payload={"role_id": 777})
    )
    assert out.status == "done" and out.result.get("noop") is None
    assert member.roles == []


def test_a_role_above_the_bot_is_refused_by_the_same_rule_the_panels_use():
    role = FakeRole(777, "Admin", position=999)
    out = run_execute(
        make_cog(FakeGuild(FakeMember(), roles=[role], bot_top=50)),
        row("role_add", payload={"role_id": 777}),
    )
    assert out.status == "refused"
    assert "spravovat nemůže" in out.error


def test_a_managed_role_is_refused():
    role = FakeRole(777, "Booster", position=3, managed=True)
    out = run_execute(
        make_cog(FakeGuild(FakeMember(), roles=[role])), row("role_add", payload={"role_id": 777})
    )
    assert out.status == "refused"


def test_a_missing_role_id_is_refused():
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("role_add", payload={}))
    assert out.status == "refused" and "role_id" in out.error


def test_an_unknown_role_is_refused():
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("role_add", payload={"role_id": 42}))
    assert out.status == "refused" and "neexistuje" in out.error


def test_message_delete_needs_a_channel_id():
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("message_delete", payload={}))
    assert out.status == "refused" and "channel_id" in out.error


def test_message_delete_removes_the_message():
    message = FakeMessage(999)
    channel = FakeChannel([message])
    out = run_execute(
        make_cog(FakeGuild(FakeMember()), channel=channel),
        row("message_delete", target_id=999, payload={"channel_id": "123"}),
    )
    assert out.status == "done" and out.result["deleted"] is True
    assert message.deleted is True


def test_deleting_an_already_deleted_message_is_an_idempotent_success():
    out = run_execute(
        make_cog(FakeGuild(FakeMember()), channel=FakeChannel()),
        row("message_delete", target_id=999, payload={"channel_id": "123"}),
    )
    assert out.status == "done" and out.result["noop"] is True


def test_warning_reset_uses_the_moderation_service(monkeypatch):
    cleared = []

    class FakeModeration:
        def warning_count(self, uid):
            return 3

        async def clear_user_warnings(self, uid):
            cleared.append(uid)

    monkeypatch.setattr("bot.services.service_loader.get_moderation", lambda: FakeModeration())
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("warning_reset"))
    assert out.status == "done"
    assert out.result["previous_count"] == 3
    assert cleared == [str(TARGET_ID)]


def test_warning_reset_without_a_running_moderation_service_is_a_failure(monkeypatch):
    monkeypatch.setattr("bot.services.service_loader.get_moderation", lambda: None)
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("warning_reset"))
    assert out.status == "failed"


def test_honeypot_reset_reports_an_empty_counter_as_a_noop(monkeypatch):
    async def fake_reset(pool, *, guild_id, user_id):
        return False

    monkeypatch.setattr(
        "bot.cogs.bot_actions_cog.HoneypotQueries.reset_user", staticmethod(fake_reset)
    )
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("honeypot_reset"))
    assert out.status == "done" and out.result["noop"] is True


def test_honeypot_reset_clears_the_counter(monkeypatch):
    async def fake_reset(pool, *, guild_id, user_id):
        return True

    monkeypatch.setattr(
        "bot.cogs.bot_actions_cog.HoneypotQueries.reset_user", staticmethod(fake_reset)
    )
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("honeypot_reset"))
    assert out.status == "done" and out.result["cleared"] is True


class FakeIPService:
    def __init__(self, banned=()):
        self.banned = set(banned)
        self.calls = []

    def is_banned(self, ip):
        return ip in self.banned

    async def ban(self, ip, *, reason, added_by, duration=None):
        self.calls.append(("ban", ip, reason, added_by, duration))
        self.banned.add(ip)
        return True, f"`{ip}` zablokována."

    async def unban(self, ip):
        self.calls.append(("unban", ip))
        if ip not in self.banned:
            return False, f"`{ip}` na banlistu nebyla."
        self.banned.discard(ip)
        return True, f"`{ip}` odblokována."


def test_ip_ban_goes_through_the_shared_service_so_cloudflare_is_updated(monkeypatch):
    service = FakeIPService()
    monkeypatch.setattr("bot.services.ip_ban_service.get_ip_ban_service", lambda: service)
    out = run_execute(
        make_cog(FakeGuild(FakeMember())),
        row("ip_ban", target_id=None, payload={"ip": "8.8.8.8", "hours": 3, "note": "skener"}),
    )
    assert out.status == "done"
    assert out.result["ip"] == "8.8.8.8" and out.result["hours"] == 3
    _, ip, reason, added_by, duration = service.calls[0]
    assert ip == "8.8.8.8" and reason == "skener"
    assert added_by.startswith("web:")
    assert duration == timedelta(hours=3)


def test_ip_ban_without_hours_is_permanent(monkeypatch):
    service = FakeIPService()
    monkeypatch.setattr("bot.services.ip_ban_service.get_ip_ban_service", lambda: service)
    out = run_execute(
        make_cog(FakeGuild(FakeMember())),
        row("ip_ban", target_id=None, payload={"ip": "8.8.8.8"}),
    )
    assert out.status == "done" and out.result["hours"] is None
    assert service.calls[0][4] is None


def test_ip_ban_refuses_private_space(monkeypatch):
    service = FakeIPService()
    monkeypatch.setattr("bot.services.ip_ban_service.get_ip_ban_service", lambda: service)
    out = run_execute(
        make_cog(FakeGuild(FakeMember())),
        row("ip_ban", target_id=None, payload={"ip": "172.18.0.5"}),
    )
    # Banning docker space would lock out our own reverse proxy.
    assert out.status == "refused"
    assert service.calls == []


def test_ip_ban_refuses_garbage(monkeypatch):
    monkeypatch.setattr("bot.services.ip_ban_service.get_ip_ban_service", lambda: FakeIPService())
    out = run_execute(
        make_cog(FakeGuild(FakeMember())),
        row("ip_ban", target_id=None, payload={"ip": "banana"}),
    )
    assert out.status == "refused"


def test_banning_an_already_banned_ip_is_an_idempotent_success(monkeypatch):
    service = FakeIPService(banned={"8.8.8.8"})
    monkeypatch.setattr("bot.services.ip_ban_service.get_ip_ban_service", lambda: service)
    out = run_execute(
        make_cog(FakeGuild(FakeMember())),
        row("ip_ban", target_id=None, payload={"ip": "8.8.8.8"}),
    )
    assert out.status == "done" and out.result["noop"] is True
    assert service.calls == []


def test_ip_unban_of_an_unbanned_address_is_an_idempotent_success(monkeypatch):
    service = FakeIPService()
    monkeypatch.setattr("bot.services.ip_ban_service.get_ip_ban_service", lambda: service)
    out = run_execute(
        make_cog(FakeGuild(FakeMember())),
        row("ip_unban", target_id=None, payload={"ip": "8.8.8.8"}),
    )
    assert out.status == "done" and out.result["noop"] is True


def test_ip_unban_removes_the_rule(monkeypatch):
    service = FakeIPService(banned={"8.8.8.8"})
    monkeypatch.setattr("bot.services.ip_ban_service.get_ip_ban_service", lambda: service)
    out = run_execute(
        make_cog(FakeGuild(FakeMember())),
        row("ip_unban", target_id=None, payload={"ip": "8.8.8.8"}),
    )
    assert out.status == "done" and out.result.get("noop") is None
    assert service.banned == set()


def test_ip_actions_fail_when_the_service_is_not_running(monkeypatch):
    monkeypatch.setattr("bot.services.ip_ban_service.get_ip_ban_service", lambda: None)
    out = run_execute(
        make_cog(FakeGuild(FakeMember())),
        row("ip_ban", target_id=None, payload={"ip": "8.8.8.8"}),
    )
    assert out.status == "failed"


def test_reload_config_forces_a_reload(monkeypatch):
    calls = []

    class FakeConfigService:
        def __init__(self):
            self.effective = {"version": "9.9"}
            self.reloads = 4

        async def reload(self, *, force=False):
            calls.append(force)
            return True

    monkeypatch.setattr(
        "bot.services.bot_config_service.get_config_service", lambda: FakeConfigService()
    )
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("reload_config", target_id=None))
    assert out.status == "done" and out.result["version"] == "9.9"
    assert calls == [True]


def test_reload_config_fails_without_the_service(monkeypatch):
    monkeypatch.setattr("bot.services.bot_config_service.get_config_service", lambda: None)
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("reload_config", target_id=None))
    assert out.status == "failed"


def test_resync_panels_delegates_to_web_panels_cog():
    class FakePanels:
        async def restore_views(self):
            return 3

    cog = make_cog(FakeGuild(FakeMember()), cogs={"WebPanelsCog": FakePanels()})
    out = run_execute(cog, row("resync_panels", target_id=None))
    assert out.status == "done" and out.result["restored"] == 3


def test_resync_panels_fails_when_the_panel_cog_is_missing():
    out = run_execute(make_cog(FakeGuild(FakeMember())), row("resync_panels", target_id=None))
    assert out.status == "failed"


# --------------------------------------------------------------------------- #
# Cog — the loop
# --------------------------------------------------------------------------- #
def _patch_pool(monkeypatch, pool):
    monkeypatch.setattr(
        "bot.cogs.bot_actions_cog.database_service", type("S", (), {"pool": pool})()
    )


def test_process_once_is_a_no_op_without_a_pool(monkeypatch):
    _patch_pool(monkeypatch, None)
    assert asyncio.run(make_cog(FakeGuild(FakeMember())).process_once()) == 0


def test_process_once_closes_every_row_exactly_once(monkeypatch):
    closed = []
    started = []
    rows = [
        row("untimeout", id=1),
        row("teleport", id=2),
        row("timeout", id=3, target_id=ACTOR_ID),
    ]

    async def fake_pending(pool, *, limit=10):
        return rows

    async def fake_started(pool, row_id):
        started.append(row_id)

    async def fake_finish(pool, row_id, *, status, error=None, result=None):
        closed.append((row_id, status))

    _patch_pool(monkeypatch, object())
    monkeypatch.setattr(BotActionsQueries, "fetch_pending", fake_pending)
    monkeypatch.setattr(BotActionsQueries, "mark_started", fake_started)
    monkeypatch.setattr(BotActionsQueries, "finish", fake_finish)

    cog = make_cog(FakeGuild(FakeMember()))
    handled = asyncio.run(cog.process_once())
    assert handled == 3
    assert started == [1, 2, 3]
    assert closed == [(1, "done"), (2, "refused"), (3, "refused")]
    assert cog.stats() == {"processed": 1, "refused": 2, "failed": 0, "stale_closed": 0}


def test_a_handler_that_explodes_becomes_a_failed_row_not_a_dead_loop(monkeypatch):
    closed = []

    async def fake_pending(pool, *, limit=10):
        return [row("timeout", id=7)]

    async def fake_started(pool, row_id):
        return None

    async def fake_finish(pool, row_id, *, status, error=None, result=None):
        closed.append((row_id, status, error))

    _patch_pool(monkeypatch, object())
    monkeypatch.setattr(BotActionsQueries, "fetch_pending", fake_pending)
    monkeypatch.setattr(BotActionsQueries, "mark_started", fake_started)
    monkeypatch.setattr(BotActionsQueries, "finish", fake_finish)

    cog = make_cog(FakeGuild(FakeMember()))

    async def boom(*a, **k):
        raise RuntimeError("nečekaná chyba")

    cog._do_timeout = boom
    assert asyncio.run(cog.process_once()) == 1
    assert closed[0][1] == "failed"
    assert "RuntimeError" in closed[0][2]


def test_the_batch_stops_when_the_row_cannot_even_be_claimed(monkeypatch):
    async def fake_pending(pool, *, limit=10):
        return [row("untimeout", id=1), row("untimeout", id=2)]

    async def fake_started(pool, row_id):
        raise RuntimeError("db down")

    _patch_pool(monkeypatch, object())
    monkeypatch.setattr(BotActionsQueries, "fetch_pending", fake_pending)
    monkeypatch.setattr(BotActionsQueries, "mark_started", fake_started)

    member = FakeMember(timed_out=True)
    cog = make_cog(FakeGuild(member))
    # Nothing was executed: we refuse to punish anyone we cannot record.
    assert asyncio.run(cog.process_once()) == 0
    assert member.calls == []


def test_the_loop_survives_a_failing_iteration(monkeypatch):
    reset_nudges()
    calls = []

    async def flaky(self, *, limit=10):
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(BotActionsCog, "process_once", flaky)
    cog = make_cog(FakeGuild(FakeMember()))

    async def scenario():
        task = asyncio.create_task(cog._loop())
        for _ in range(5):
            nudge("actions")
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert calls, "the loop must keep running after an exception"


def test_is_timed_out_helper():
    assert _is_timed_out(FakeMember(timed_out=True)) is True
    assert _is_timed_out(FakeMember(timed_out=False)) is False
    # A stub without is_timed_out() falls back to the attribute.
    stub = type("M", (), {"timed_out_until": None})()
    assert _is_timed_out(stub) is False
    stub2 = type("M", (), {"timed_out_until": datetime.now(UTC) + timedelta(hours=1)})()
    assert _is_timed_out(stub2) is True
    past = type("M", (), {"timed_out_until": datetime.now(UTC) - timedelta(hours=1)})()
    assert _is_timed_out(past) is False


# --------------------------------------------------------------------------- #
# /internal/nudge — authorisation
# --------------------------------------------------------------------------- #
def test_bearer_token_must_match_exactly():
    assert authorize_internal("Bearer s3cret", "s3cret") is True
    assert authorize_internal("bearer s3cret", "s3cret") is True
    assert authorize_internal("Bearer  s3cret ", "s3cret") is True
    assert authorize_internal("Bearer wrong", "s3cret") is False
    assert authorize_internal("Bearer s3cre", "s3cret") is False


def test_a_missing_token_on_either_side_is_never_a_pass():
    assert authorize_internal(None, "s3cret") is False
    assert authorize_internal("", "s3cret") is False
    assert authorize_internal("Bearer x", None) is False
    assert authorize_internal("Bearer x", "") is False
    assert authorize_internal(None, None) is False


def test_other_authorization_schemes_are_rejected():
    assert authorize_internal("Basic czo=", "s3cret") is False
    assert authorize_internal("s3cret", "s3cret") is False
    assert authorize_internal("Bearer", "s3cret") is False


def test_internal_token_reads_the_environment(monkeypatch):
    monkeypatch.delenv("BOT_INTERNAL_TOKEN", raising=False)
    assert internal_token() is None
    monkeypatch.setenv("BOT_INTERNAL_TOKEN", "   ")
    assert internal_token() is None
    monkeypatch.setenv("BOT_INTERNAL_TOKEN", " abc ")
    assert internal_token() == "abc"


@pytest.mark.parametrize(
    "header",
    [
        "X-Forwarded-For",
        "X-Real-IP",
        "CF-Connecting-IP",
        "CF-Ray",
        "Via",
        "Forwarded",
        "X-Forwarded-Proto",
        "True-Client-IP",
    ],
)
def test_any_proxy_fingerprint_marks_the_request_as_external(header):
    assert looks_proxied(CIMultiDict({header: "1.2.3.4"})) is True


def test_proxy_detection_is_case_insensitive_like_real_headers():
    assert looks_proxied(CIMultiDict({"x-forwarded-for": "1.2.3.4"})) is True
    assert looks_proxied(CIMultiDict({"cf-ray": "abc"})) is True


def test_a_plain_docker_request_is_not_proxied():
    assert looks_proxied(CIMultiDict({"Host": "vsb-bot", "Content-Type": "application/json"})) is (
        False
    )
    assert looks_proxied(CIMultiDict()) is False


def test_only_private_peers_count_as_internal():
    assert is_internal_peer("172.18.0.7") is True
    assert is_internal_peer("10.0.0.1") is True
    assert is_internal_peer("127.0.0.1") is True
    assert is_internal_peer("192.168.1.9") is True
    assert is_internal_peer("8.8.8.8") is False
    assert is_internal_peer("not-an-ip") is False
    assert is_internal_peer(None) is False
    assert is_internal_peer("") is False


def test_nudge_body_parsing():
    assert parse_nudge_body({"co": "actions"}) == "actions"
    assert parse_nudge_body({"co": "PANELS"}) == "panels"
    assert parse_nudge_body({"co": "everything"}) is None
    assert parse_nudge_body({"what": "actions"}) is None
    assert parse_nudge_body(None) is None
    assert parse_nudge_body("actions") is None
    assert parse_nudge_body([]) is None


# --------------------------------------------------------------------------- #
# /internal/nudge — wiring on the (publicly reachable) web server
# --------------------------------------------------------------------------- #
class FakeRequest:
    def __init__(self, headers=None, remote="172.18.0.5", path="/internal/nudge", body=None):
        self.headers = CIMultiDict(headers or {})
        self.remote = remote
        self.path = path
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _server(monkeypatch, token="s3cret"):
    if token is None:
        monkeypatch.delenv("BOT_INTERNAL_TOKEN", raising=False)
    else:
        monkeypatch.setenv("BOT_INTERNAL_TOKEN", token)
    return OAuthWebServer(auth_service=None, host="127.0.0.1", port=0)


def _routes(server):
    return {
        getattr(r, "resource", None) and r.resource.canonical for r in server.app.router.routes()
    }


def test_without_a_token_the_endpoint_is_not_registered_at_all(monkeypatch):
    server = _server(monkeypatch, token=None)
    assert server.internal_token is None
    assert "/internal/nudge" not in _routes(server)


def test_with_a_token_the_endpoint_exists(monkeypatch):
    server = _server(monkeypatch)
    assert "/internal/nudge" in _routes(server)


def test_a_proxied_request_is_treated_as_nonexistent(monkeypatch):
    server = _server(monkeypatch)
    request = FakeRequest(headers={"X-Forwarded-For": "1.2.3.4", "Authorization": "Bearer s3cret"})
    assert server._internal_request_allowed(request) is False


def test_a_public_peer_is_treated_as_nonexistent(monkeypatch):
    server = _server(monkeypatch)
    # 8.8.8.8 rather than a documentation range: Python classifies 203.0.113.0/24
    # as private, which is harmless (it is unroutable) but useless as a test.
    request = FakeRequest(remote="8.8.8.8", headers={"Authorization": "Bearer s3cret"})
    assert server._internal_request_allowed(request) is False


def test_a_docker_sibling_passes_the_origin_gate(monkeypatch):
    server = _server(monkeypatch)
    request = FakeRequest(headers={"Authorization": "Bearer s3cret"})
    assert server._internal_request_allowed(request) is True


def test_the_origin_gate_is_shut_when_no_token_is_configured(monkeypatch):
    server = _server(monkeypatch, token=None)
    assert server._internal_request_allowed(FakeRequest()) is False


def test_nudge_handler_accepts_a_valid_request(monkeypatch):
    reset_nudges()
    server = _server(monkeypatch)
    request = FakeRequest(headers={"Authorization": "Bearer s3cret"}, body={"co": "actions"})
    response = asyncio.run(server.handle_internal_nudge(request))
    assert response.status == 202
    assert b'"ok": true' in response.body or b'"ok":true' in response.body
    assert nudge_stats()["actions"] == 1
    assert server.nudges_accepted == 1


def test_nudge_handler_hides_itself_from_a_bad_token(monkeypatch):
    reset_nudges()
    server = _server(monkeypatch)
    request = FakeRequest(headers={"Authorization": "Bearer wrong"}, body={"co": "actions"})
    response = asyncio.run(server.handle_internal_nudge(request))
    assert response.status == 404
    assert nudge_stats()["actions"] == 0
    assert server.nudges_rejected == 1


def test_nudge_handler_rejects_an_unknown_target(monkeypatch):
    reset_nudges()
    server = _server(monkeypatch)
    request = FakeRequest(headers={"Authorization": "Bearer s3cret"}, body={"co": "everything"})
    response = asyncio.run(server.handle_internal_nudge(request))
    assert response.status == 400
    assert nudge_stats() == {"actions": 0, "panels": 0, "config": 0}


def test_nudge_handler_survives_a_malformed_body(monkeypatch):
    reset_nudges()
    server = _server(monkeypatch)
    request = FakeRequest(headers={"Authorization": "Bearer s3cret"}, body=ValueError("not json"))
    response = asyncio.run(server.handle_internal_nudge(request))
    assert response.status == 400


def test_the_middleware_blocks_internal_paths_arriving_through_the_proxy(monkeypatch):
    server = _server(monkeypatch)

    async def handler(_request):  # pragma: no cover - must never run
        raise AssertionError("the handler must not be reached")

    request = FakeRequest(
        headers={"CF-Connecting-IP": "1.2.3.4", "Authorization": "Bearer s3cret"},
        path="/internal/nudge",
    )
    response = asyncio.run(server._security_middleware(request, handler))
    assert response.status == 404


def test_the_middleware_blocks_unregistered_internal_paths_too(monkeypatch):
    server = _server(monkeypatch)

    async def handler(_request):  # pragma: no cover - must never run
        raise AssertionError("the handler must not be reached")

    request = FakeRequest(remote="8.8.8.8", path="/internal/whatever")
    response = asyncio.run(server._security_middleware(request, handler))
    assert response.status == 404


def test_webserver_module_exposes_the_contract_names():
    # The web builds against these; renaming one is a contract break.
    for name in ("internal_token", "authorize_internal", "parse_nudge_body", "INTERNAL_PREFIX"):
        assert hasattr(webserver, name)


# --------------------------------------------------------------------------- #
# Admin log — zásah z webu musí být vidět i na Discordu
# --------------------------------------------------------------------------- #
def test_web_log_level_separates_a_refusal_from_an_outage():
    # Odmítnutí je odpověď (jantarově), selhání je porucha (červeně).
    assert web_log_level("refused", "ban") == "WARNING"
    assert web_log_level("failed", "ban") == "ERROR"
    # Provedený trest zůstává oranžový, ať se v kanálu nepřehlédne.
    assert web_log_level("done", "ban") == "WARNING"
    assert web_log_level("done", "reload_config") == "SUCCESS"


def test_result_summary_translates_the_jsonb_into_a_sentence():
    assert result_summary({}) == "—"
    assert result_summary(None) == "—"
    assert result_summary({"noop": True, "reason": "už zabanovaný je"}).startswith("beze změny")
    assert result_summary({"minutes": 30, "banned": True}) == "`minutes`: 30, `banned`: ano"


def test_target_label_never_mentions_a_message_id_as_a_person():
    assert target_label("ban", TARGET_ID) == f"<@{TARGET_ID}>"
    assert target_label("message_delete", 999) == "zpráva `999`"
    assert target_label("reload_config", None) is None


def test_web_log_entry_lands_in_the_same_service_as_the_slash_commands():
    entry = web_log_entry(
        row_id=42,
        kind="ban",
        status="done",
        target_id=TARGET_ID,
        requested_by=ACTOR_ID,
        requester_name="Ka$heK",
        reason="spam v #general",
        result={"banned": True, "delete_days": 1},
    )
    # Stejná služba jako `admin.py::_mod_log` -> stejné vlákno admin kanálu.
    assert entry["service"] == WEB_LOG_SERVICE
    assert entry["level"] == "WARNING"
    # Číslo požadavku je v nadpisu i proto, že logger dedupuje podle nadpisu:
    # dva bany do 30 s by se jinak slily v jeden.
    assert "#42" in entry["title"]
    assert "web" in entry["fields"]["Zdroj"]
    assert entry["fields"]["Moderátor"] == f"<@{ACTOR_ID}> (Ka$heK)"
    assert entry["fields"]["Cíl"] == f"<@{TARGET_ID}> (`{TARGET_ID}`)"
    assert entry["fields"]["Důvod"] == "spam v #general"
    assert "banned" in entry["fields"]["Výsledek"]
    assert f"<@{ACTOR_ID}>" in entry["description"]


def test_web_log_entry_explains_a_refusal_instead_of_staying_silent():
    entry = web_log_entry(
        row_id=7,
        kind="timeout",
        status="refused",
        target_id=TARGET_ID,
        requested_by=ACTOR_ID,
        requester_name="admin",
        reason="test",
        error="Cíl má vyšší roli než bot",
    )
    assert entry["level"] == "WARNING"
    assert entry["fields"]["Proč odmítnuto"] == "Cíl má vyšší roli než bot"
    assert "Výsledek" not in entry["fields"]


def test_web_log_entry_survives_a_row_with_nothing_in_it():
    entry = web_log_entry(row_id=None, kind=None, status=None)
    assert entry["service"] == WEB_LOG_SERVICE
    assert entry["fields"]["Důvod"] == "n/a"
    assert "Cíl" not in entry["fields"]
    assert entry["description"].startswith("web →")


class FakeEmbedLogger:
    def __init__(self, boom=False):
        self.calls = []
        self.boom = boom

    async def log_custom(self, **kwargs):
        if self.boom:
            raise RuntimeError("Discord je pryč")
        self.calls.append(kwargs)


def test_process_once_announces_every_finished_row(monkeypatch):
    async def fake_pending(pool, *, limit=10):
        return [row("untimeout", id=1), row("teleport", id=2)]

    async def fake_started(pool, row_id):
        return None

    async def fake_finish(pool, row_id, *, status, error=None, result=None):
        return None

    _patch_pool(monkeypatch, object())
    monkeypatch.setattr(BotActionsQueries, "fetch_pending", fake_pending)
    monkeypatch.setattr(BotActionsQueries, "mark_started", fake_started)
    monkeypatch.setattr(BotActionsQueries, "finish", fake_finish)

    cog = make_cog(FakeGuild(FakeMember()))
    cog.bot.embed_logger = FakeEmbedLogger()
    assert asyncio.run(cog.process_once()) == 2
    # Odmítnutí se hlásí taky — ticho by z „bot to odmítl“ udělalo „nic se nestalo“.
    assert len(cog.bot.embed_logger.calls) == 2
    assert {c["service"] for c in cog.bot.embed_logger.calls} == {WEB_LOG_SERVICE}


def test_a_broken_admin_log_never_changes_the_outcome(monkeypatch):
    closed = []

    async def fake_pending(pool, *, limit=10):
        return [row("untimeout", id=5)]

    async def fake_started(pool, row_id):
        return None

    async def fake_finish(pool, row_id, *, status, error=None, result=None):
        closed.append((row_id, status))

    _patch_pool(monkeypatch, object())
    monkeypatch.setattr(BotActionsQueries, "fetch_pending", fake_pending)
    monkeypatch.setattr(BotActionsQueries, "mark_started", fake_started)
    monkeypatch.setattr(BotActionsQueries, "finish", fake_finish)

    cog = make_cog(FakeGuild(FakeMember(timed_out=True)))
    cog.bot.embed_logger = FakeEmbedLogger(boom=True)
    assert asyncio.run(cog.process_once()) == 1
    assert closed == [(5, "done")]


def test_a_row_that_could_not_be_closed_is_not_announced(monkeypatch):
    async def fake_pending(pool, *, limit=10):
        return [row("untimeout", id=9)]

    async def fake_started(pool, row_id):
        return None

    async def fake_finish(pool, row_id, *, status, error=None, result=None):
        raise RuntimeError("db down")

    _patch_pool(monkeypatch, object())
    monkeypatch.setattr(BotActionsQueries, "fetch_pending", fake_pending)
    monkeypatch.setattr(BotActionsQueries, "mark_started", fake_started)
    monkeypatch.setattr(BotActionsQueries, "finish", fake_finish)

    cog = make_cog(FakeGuild(FakeMember(timed_out=True)))
    cog.bot.embed_logger = FakeEmbedLogger()
    # Řádek zůstává pending a provede se znovu — hlásit ho teď by znamenalo
    # dva embedy o jednom zásahu.
    assert asyncio.run(cog.process_once()) == 0
    assert cog.bot.embed_logger.calls == []
