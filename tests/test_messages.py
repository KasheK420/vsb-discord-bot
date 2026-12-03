"""
Unit tests for messages configured from the web (contract §3.2 and §7):

  * ``bot.utils.variables``        — variable substitution in texts and specs,
  * ``bot.utils.messages_config``  — the ``messages`` section and keyword rules,
  * ``bot.utils.schedule_logic``   — cron parser and next-run calculation,
  * ``bot.cogs.messages_cog``      — the scheduled-message loop and keywords.

These functions post messages to a public channel of a 3000-member server and
hand out roles. Anything that can be set from the browser is therefore also
tested in its broken form: a bad regex, an impossible cron, an empty payload.

Run from the repository root:
    .venv/Scripts/python.exe -m pytest tests/test_messages.py -v
"""

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import discord

from bot.cogs.messages_cog import MessagesCog, message_kwargs
from bot.database.queries.scheduled_messages_queries import (
    ScheduledMessagesQueries,
    _decode,
)
from bot.utils.events_logic import prague_tz
from bot.utils.messages_config import (
    MESSAGES_DEFAULTS,
    compile_keyword_rules,
    merge_legacy_autoroles,
    normalize_keyword_rule,
    normalize_messages_config,
    rule_applies,
    rule_matches,
    validate_message_payload,
)
from bot.utils.schedule_logic import (
    MIN_INTERVAL_MIN,
    CronError,
    is_stale_once,
    is_valid_cron,
    next_cron_run,
    next_interval_run,
    parse_cron,
    plan_next_run,
)
from bot.utils.variables import (
    SAMPLE_VALUES,
    build_context,
    has_variables,
    highest_role_name,
    normalize_name,
    render,
    render_embed,
    render_spec,
    spec_role_ids,
    unknown_names,
)

TZ = prague_tz()


def prague(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=TZ)


# =========================================================================== #
# 1. Variables
# =========================================================================== #


def test_render_substitutes_known_variables():
    out = render("Vítej {user} na {server}!", {"user": "@novak", "server": "VŠB"})
    assert out == "Vítej @novak na VŠB!"


def test_unknown_variable_stays_verbatim():
    """A typo in the text must neither crash the message nor silently mangle it."""
    assert render("Ahoj {nekdo_neznamy}", {"user": "@n"}) == "Ahoj {nekdo_neznamy}"
    assert render("{ mezery uvnitř }", {}) == "{ mezery uvnitř }"


def test_double_brace_is_a_literal_brace():
    assert render("{{user}} se nedosadí", {"user": "@n"}) == "{user} se nedosadí"
    assert render("{{{user}}}", {"user": "@n"}) == "{@n}"


def test_name_matching_ignores_case_spaces_and_diacritics():
    values = {"počet_členů": "2 480"}
    for token in ("{počet_členů}", "{Počet_Členů}", "{pocet_clenu}", "{ POCET_CLENU }"):
        assert render(token, values) == "2 480"


def test_normalize_name_strips_diacritics():
    assert normalize_name(" Počet_Členů ") == "pocet_clenu"


def test_render_truncates_to_the_limit():
    assert render("{server}", {"server": "x" * 300}, limit=256) == "x" * 256


@pytest.mark.parametrize("bad", [None, 123, [], {}, ""])
def test_render_tolerates_non_text(bad):
    assert render(bad, {"user": "@n"}) == ""


def test_has_variables_ignores_escaped_braces():
    assert has_variables("{user}") is True
    assert has_variables("{{user}}") is False
    assert has_variables("bez proměnných") is False


def test_unknown_names_lists_first_occurrences_only():
    assert unknown_names("{user} {xyz} {xyz} {abc}", SAMPLE_VALUES) == ["xyz", "abc"]


def test_build_context_omits_missing_values_and_formats_the_count():
    ctx = build_context(server="VŠB", member_count=2480)
    assert ctx == {"server": "VŠB", "počet_členů": "2\u00a0480"}
    assert "user" not in ctx  # -> `{user}` stays visible in the text


def test_build_context_survives_a_nonsense_member_count():
    assert build_context(member_count="hodně")["počet_členů"] == "hodně"


def test_render_embed_covers_every_text_and_leaves_urls_alone():
    embed = {
        "title": "{server}",
        "description": "Ahoj {user}",
        "url": "https://example.com/{user}",
        "author": {"name": "{server}", "icon_url": "https://e.cz/i.png"},
        "footer": {"text": "{počet_členů} členů"},
        "fields": [{"name": "{server}", "value": "{user}", "inline": False}],
    }
    out = render_embed(embed, {"user": "@n", "server": "VŠB", "počet_členů": "10"})
    assert out["title"] == "VŠB"
    assert out["description"] == "Ahoj @n"
    assert out["url"] == "https://example.com/{user}"  # URLs are not substituted
    assert out["author"]["name"] == "VŠB"
    assert out["footer"]["text"] == "10 členů"
    assert out["fields"][0] == {"name": "VŠB", "value": "@n", "inline": False}


def test_render_spec_does_not_mutate_the_input():
    spec = {"panel_id": "p", "content": "{user}", "embed": None, "rows": []}
    out = render_spec(spec, {"user": "@n"})
    assert out["content"] == "@n"
    assert spec["content"] == "{user}"  # the same spec can be reused for the next member


def test_render_spec_clamps_a_title_that_grew_past_the_limit():
    spec = {
        "panel_id": "p",
        "content": None,
        "embed": {"title": "{server}", "type": "rich"},
        "rows": [],
    }
    out = render_spec(spec, {"server": "N" * 400})
    assert len(out["embed"]["title"]) == 256


def test_render_spec_without_context_returns_the_input_unchanged():
    spec = {"panel_id": "p", "content": "{user}", "embed": None, "rows": []}
    assert render_spec(spec, None) is spec


def test_render_spec_renders_component_labels():
    spec = {
        "panel_id": "p",
        "content": None,
        "embed": None,
        "rows": [
            {"type": "buttons", "buttons": [{"kind": "button", "label": "{server}"}]},
            {
                "type": "select",
                "placeholder": "{server}",
                "options": [{"label": "{server}", "description": "{server}"}],
            },
        ],
    }
    out = render_spec(spec, {"server": "VŠB"})
    assert out["rows"][0]["buttons"][0]["label"] == "VŠB"
    assert out["rows"][1]["placeholder"] == "VŠB"
    assert out["rows"][1]["options"][0]["label"] == "VŠB"
    assert out["rows"][1]["options"][0]["description"] == "VŠB"


# --------------------------------------------------------------------------- #
# `{role}`: two sources, literal elsewhere (§6)
# --------------------------------------------------------------------------- #


class _Role:
    def __init__(self, role_id, name, position, default=False):
        self.id = role_id
        self.name = name
        self.position = position
        self._default = default

    def is_default(self):
        return self._default


def test_highest_role_name_picks_the_top_real_role():
    roles = [
        _Role(1, "@everyone", 0, default=True),
        _Role(2, "Student", 5),
        _Role(3, "Ověřený student", 9),
    ]
    assert highest_role_name(roles) == "Ověřený student"


def test_highest_role_name_ignores_everyone_and_junk():
    # A newcomer has only @everyone -> no value, the token stays literal.
    assert highest_role_name([_Role(1, "@everyone", 0, default=True)]) is None
    assert highest_role_name([]) is None
    assert highest_role_name(None) is None
    assert highest_role_name([object(), _Role(2, "Student", 3)]) == "Student"


def test_spec_role_ids_collects_buttons_and_options_without_duplicates():
    spec = {
        "rows": [
            {
                "type": "buttons",
                "buttons": [
                    {"kind": "button", "role_id": 10},
                    {"kind": "link"},  # a link has no role
                    {"kind": "button", "role_id": 10},
                ],
            },
            {"type": "select", "options": [{"role_id": 11}, {"role_id": 0}, "junk"]},
        ]
    }
    assert spec_role_ids(spec) == [10, 11]
    assert spec_role_ids(None) == []


def test_render_spec_resolves_role_per_component():
    spec = {
        "panel_id": "p",
        "content": "Vyber si: {role}",
        "embed": None,
        "rows": [
            {
                "type": "buttons",
                "buttons": [
                    {"kind": "button", "role_id": 10, "label": "Chci {role}"},
                    {"kind": "button", "role_id": 11, "label": "Chci {role}"},
                ],
            },
            {
                "type": "select",
                "options": [{"role_id": 11, "label": "{role}", "description": "role {role}"}],
            },
        ],
    }
    out = render_spec(spec, {"server": "VŠB"}, role_names={10: "FEI", 11: "EKF"})
    assert out["rows"][0]["buttons"][0]["label"] == "Chci FEI"
    assert out["rows"][0]["buttons"][1]["label"] == "Chci EKF"
    assert out["rows"][1]["options"][0]["label"] == "EKF"
    assert out["rows"][1]["options"][0]["description"] == "role EKF"
    # In the panel's shared text `{role}` has no value; the panel grants several.
    assert out["content"] == "Vyber si: {role}"


def test_render_spec_keeps_role_literal_when_the_role_is_unknown():
    # Role deleted between saving and publishing: an empty label would be worse.
    spec = {
        "panel_id": "p",
        "content": None,
        "embed": None,
        "rows": [
            {"type": "buttons", "buttons": [{"kind": "button", "role_id": 99, "label": "{role}"}]}
        ],
    }
    out = render_spec(spec, {"server": "VŠB"}, role_names={10: "FEI"})
    assert out["rows"][0]["buttons"][0]["label"] == "{role}"


def test_render_spec_runs_for_role_names_alone():
    spec = {
        "panel_id": "p",
        "content": None,
        "embed": None,
        "rows": [
            {"type": "buttons", "buttons": [{"kind": "button", "role_id": 10, "label": "{role}"}]}
        ],
    }
    out = render_spec(spec, None, role_names={10: "FEI"})
    assert out["rows"][0]["buttons"][0]["label"] == "FEI"


# =========================================================================== #
# 2. The `messages` section
# =========================================================================== #


def test_defaults_are_all_off():
    cfg = normalize_messages_config(MESSAGES_DEFAULTS)
    assert cfg["welcome"]["enabled"] is False
    assert cfg["goodbye"]["enabled"] is False
    assert cfg["autorole"]["enabled"] is False
    assert cfg["keywords"]["enabled"] is False
    assert cfg["autorole"]["role_ids"] == []
    assert cfg["keywords"]["rules"] == []


@pytest.mark.parametrize("junk", [None, "text", 42, [], {"welcome": "ne"}])
def test_normalize_survives_any_junk(junk):
    cfg = normalize_messages_config(junk)
    assert cfg["welcome"]["enabled"] is False
    assert set(cfg) == {"welcome", "goodbye", "autorole", "keywords", "commands"}


def test_channel_id_accepts_a_string_and_rejects_zero():
    cfg = normalize_messages_config({"welcome": {"channel_id": "689887222963961893"}})
    assert cfg["welcome"]["channel_id"] == 689887222963961893
    assert normalize_messages_config({"welcome": {"channel_id": 0}})["welcome"]["channel_id"] == 0
    assert normalize_messages_config({"welcome": {"channel_id": -5}})["welcome"]["channel_id"] == 0


def test_role_ids_drop_duplicates_and_garbage_but_keep_order():
    cfg = normalize_messages_config({"autorole": {"role_ids": [5, "7", 5, None, "abc", 9]}})
    assert cfg["autorole"]["role_ids"] == [5, 7, 9]


def test_delay_is_clamped():
    assert (
        normalize_messages_config({"autorole": {"delay_sec": 99999}})["autorole"]["delay_sec"]
        == 3600
    )
    assert normalize_messages_config({"autorole": {"delay_sec": -1}})["autorole"]["delay_sec"] == 0


# --------------------------------------------------------------------------- #
# Automatic roles: single source of truth
# --------------------------------------------------------------------------- #


def test_autorole_section_has_a_bot_list_too():
    cfg = normalize_messages_config({"autorole": {"bot_role_ids": ["7", 7, 9]}})["autorole"]
    assert cfg["bot_role_ids"] == [7, 9]
    assert normalize_messages_config(MESSAGES_DEFAULTS)["autorole"]["bot_role_ids"] == []


def test_merge_legacy_is_a_noop_when_the_old_table_is_empty():
    assert merge_legacy_autoroles({}, legacy_human=[], legacy_bot=[]) is None
    assert merge_legacy_autoroles(None, legacy_human=None, legacy_bot=None) is None


def test_merge_legacy_unions_both_lists_and_turns_the_section_on():
    # Today roles are handed out from BOTH sources, so the union is the only
    # option that does not silently take away a role someone used to get.
    patch = merge_legacy_autoroles(
        {"autorole": {"role_ids": [1, 2], "enabled": False}},
        legacy_human=[2, 3],
        legacy_bot=[],
    )
    assert patch["role_ids"] == [1, 2, 3]
    assert patch["enabled"] is True
    # No bots in the table -> `skip_bots` is left untouched.
    assert "skip_bots" not in patch


def test_merge_legacy_reenables_bots_when_the_old_table_had_them():
    patch = merge_legacy_autoroles(
        {"autorole": {"skip_bots": True}}, legacy_human=[], legacy_bot=[42]
    )
    assert patch["bot_role_ids"] == [42]
    assert patch["skip_bots"] is False
    assert patch["enabled"] is True


def test_merge_legacy_is_idempotent():
    # If emptying the old table failed, a second pass must not duplicate or
    # overwrite anything.
    first = merge_legacy_autoroles({}, legacy_human=[5], legacy_bot=[6])
    second = merge_legacy_autoroles({"autorole": first}, legacy_human=[5], legacy_bot=[6])
    assert second["role_ids"] == first["role_ids"] == [5]
    assert second["bot_role_ids"] == first["bot_role_ids"] == [6]


# --------------------------------------------------------------------------- #
# Message payload
# --------------------------------------------------------------------------- #


def test_message_payload_reuses_the_panel_validation():
    spec, errors = validate_message_payload({"embed": {"title": "Ahoj"}}, where="msg-welcome")
    assert errors == []
    assert spec["embed"]["title"] == "Ahoj"
    assert spec["rows"] == []


def test_message_payload_rejects_components():
    spec, errors = validate_message_payload(
        {"content": "x", "components": [{"type": "buttons", "buttons": []}]}, where="msg-welcome"
    )
    assert spec is None
    assert "tlačítka" in errors[0]


def test_message_payload_rejects_an_empty_message():
    assert validate_message_payload({}, where="msg-welcome")[0] is None
    assert validate_message_payload(None, where="msg-welcome")[0] is None


def test_message_payload_enforces_discord_limits():
    spec, errors = validate_message_payload({"embed": {"title": "x" * 300}}, where="msg-welcome")
    assert spec is None
    assert any("256" in e for e in errors)


# --------------------------------------------------------------------------- #
# Keywords
# --------------------------------------------------------------------------- #


def good_rule(**over):
    rule = {"id": "menza", "pattern": "kde je menza", "reaction": "🍽️"}
    rule.update(over)
    return rule


def test_rule_needs_a_valid_id():
    assert normalize_keyword_rule(good_rule(id=""), 0)[0] is None
    assert normalize_keyword_rule(good_rule(id="Velké Písmeno"), 0)[0] is None
    assert normalize_keyword_rule(good_rule(id="a" * 41), 0)[0] is None


def test_rule_that_does_nothing_is_rejected():
    rule, error = normalize_keyword_rule({"id": "nic", "pattern": "x"}, 0)
    assert rule is None
    assert "nic nedělá" in error


def test_rule_with_a_broken_reply_payload_is_rejected():
    rule, error = normalize_keyword_rule(
        good_rule(reaction="", reply={"embed": {"title": "x" * 300}}), 0
    )
    assert rule is None
    assert "256" in error


def test_broken_regex_skips_only_that_rule():
    rules, problems = compile_keyword_rules(
        [good_rule(id="spatny", match="regex", pattern="([a-z"), good_rule(id="dobry")]
    )
    assert [r["id"] for r in rules] == ["dobry"]
    assert any("vadný regulární výraz" in p for p in problems)


def test_duplicate_rule_ids_keep_the_first():
    rules, problems = compile_keyword_rules(
        [good_rule(pattern="první"), good_rule(pattern="druhý")]
    )
    assert len(rules) == 1
    assert rules[0]["pattern"] == "první"
    assert any("dvakrát" in p for p in problems)


def test_contains_is_case_insensitive_by_default():
    rules, _ = compile_keyword_rules([good_rule(pattern="Menza")])
    assert rule_matches(rules[0], "kde je ta MENZA?") is True


def test_case_sensitive_rule_respects_case():
    rules, _ = compile_keyword_rules([good_rule(pattern="Menza", case_sensitive=True)])
    assert rule_matches(rules[0], "menza") is False
    assert rule_matches(rules[0], "Menza") is True


def test_word_match_does_not_fire_inside_a_longer_word():
    rules, _ = compile_keyword_rules([good_rule(match="word", pattern="ban")])
    assert rule_matches(rules[0], "dostal ban") is True
    assert rule_matches(rules[0], "koupil banán") is False


def test_contains_would_fire_inside_a_longer_word():
    """The difference between contains and word is the whole reason both exist."""
    rules, _ = compile_keyword_rules([good_rule(match="contains", pattern="ban")])
    assert rule_matches(rules[0], "koupil banán") is True


def test_regex_special_chars_are_escaped_in_contains():
    rules, _ = compile_keyword_rules([good_rule(pattern="c++")])
    assert rule_matches(rules[0], "umím c++") is True


def test_pattern_is_scanned_only_up_to_the_cap():
    rules, _ = compile_keyword_rules([good_rule(pattern="konec")])
    assert rule_matches(rules[0], "x" * 5000 + "konec") is False


def test_rule_applies_respects_channel_lists():
    rule = compile_keyword_rules([good_rule(channels=[10, 20])])[0][0]
    assert rule_applies(rule, channel_id=10, author_is_bot=False) is True
    assert rule_applies(rule, channel_id=99, author_is_bot=False) is False

    rule = compile_keyword_rules([good_rule(ignore_channels=[10])])[0][0]
    assert rule_applies(rule, channel_id=10, author_is_bot=False) is False
    assert rule_applies(rule, channel_id=11, author_is_bot=False) is True


def test_rule_ignores_bots_by_default():
    rule = compile_keyword_rules([good_rule()])[0][0]
    assert rule_applies(rule, channel_id=1, author_is_bot=True) is False
    rule = compile_keyword_rules([good_rule(ignore_bots=False)])[0][0]
    assert rule_applies(rule, channel_id=1, author_is_bot=True) is True


def test_disabled_rule_never_applies():
    rule = compile_keyword_rules([good_rule(enabled=False)])[0][0]
    assert rule_applies(rule, channel_id=1, author_is_bot=False) is False


# =========================================================================== #
# 3. Cron
# =========================================================================== #


def test_cron_star_covers_the_whole_range():
    spec = parse_cron("* * * * *")
    assert len(spec.minutes) == 60
    assert len(spec.hours) == 24
    assert spec.day_restricted is False
    assert spec.weekday_restricted is False


def test_cron_single_value():
    spec = parse_cron("0 9 * * *")
    assert spec.minutes == frozenset({0})
    assert spec.hours == frozenset({9})


def test_cron_list_and_range_and_step():
    assert parse_cron("0,30 * * * *").minutes == frozenset({0, 30})
    assert parse_cron("0 9-11 * * *").hours == frozenset({9, 10, 11})
    assert parse_cron("*/15 * * * *").minutes == frozenset({0, 15, 30, 45})
    assert parse_cron("0-30/10 * * * *").minutes == frozenset({0, 10, 20, 30})
    assert parse_cron("0 8,12-14,20 * * *").hours == frozenset({8, 12, 13, 14, 20})


def test_cron_sunday_is_zero_and_seven():
    assert parse_cron("0 9 * * 7").weekdays == frozenset({0})
    assert parse_cron("0 9 * * 0,7").weekdays == frozenset({0})


@pytest.mark.parametrize(
    "bad",
    [
        "",
        None,
        "* * * *",  # four fields
        "* * * * * *",  # six fields
        "60 * * * *",  # minute out of range
        "* 24 * * *",  # hour out of range
        "0 0 0 * *",  # day 0 does not exist
        "0 0 * 13 *",  # month 13
        "0 0 * * 8",  # weekday 8
        "10-5 * * * *",  # reversed range
        "MON * * * *",  # names are not supported
        "@daily",
        "*/0 * * * *",  # zero step
        "0,, * * * *",  # empty item
    ],
)
def test_cron_rejects_nonsense(bad):
    with pytest.raises(CronError):
        parse_cron(bad)
    assert is_valid_cron(bad) is False


def test_cron_error_is_czech_and_names_the_field():
    with pytest.raises(CronError) as e:
        parse_cron("* 25 * * *")
    assert "hodina" in str(e.value)


def test_next_cron_run_finds_today_then_tomorrow():
    spec = parse_cron("0 9 * * *")
    assert next_cron_run(spec, prague(2026, 7, 28, 8, 0), tz=TZ) == prague(2026, 7, 28, 9, 0)
    # The boundary is exclusive: at 9:00 the search finds tomorrow's 9:00,
    # otherwise the message would be sent twice in the same minute.
    assert next_cron_run(spec, prague(2026, 7, 28, 9, 0), tz=TZ) == prague(2026, 7, 29, 9, 0)


def test_next_cron_run_every_quarter_hour():
    spec = parse_cron("*/15 * * * *")
    assert next_cron_run(spec, prague(2026, 7, 28, 10, 7), tz=TZ) == prague(2026, 7, 28, 10, 15)
    assert next_cron_run(spec, prague(2026, 7, 28, 23, 50), tz=TZ) == prague(2026, 7, 29, 0, 0)


def test_next_cron_run_weekday():
    # 2026-07-28 is a Tuesday; the next Monday is August 3.
    spec = parse_cron("0 9 * * 1")
    assert next_cron_run(spec, prague(2026, 7, 28, 12, 0), tz=TZ) == prague(2026, 8, 3, 9, 0)


def test_next_cron_run_day_of_month():
    spec = parse_cron("30 7 1 * *")
    assert next_cron_run(spec, prague(2026, 7, 28, 12, 0), tz=TZ) == prague(2026, 8, 1, 7, 30)


def test_day_and_weekday_are_a_union_like_real_cron():
    """``0 0 13 * 5`` = on the 13th OR on Friday, as cron does everywhere else."""
    spec = parse_cron("0 0 13 * 5")
    # 2026-08-13 is a Thursday -> matches because of the day of month.
    assert next_cron_run(spec, prague(2026, 8, 12, 12, 0), tz=TZ) == prague(2026, 8, 13, 0, 0)
    # 2026-08-14 is a Friday -> matches because of the weekday.
    assert next_cron_run(spec, prague(2026, 8, 13, 12, 0), tz=TZ) == prague(2026, 8, 14, 0, 0)


def test_next_cron_run_returns_none_for_an_impossible_date():
    assert next_cron_run(parse_cron("0 0 30 2 *"), prague(2026, 1, 1), tz=TZ) is None


def test_next_cron_run_finds_a_leap_day():
    got = next_cron_run(parse_cron("0 12 29 2 *"), prague(2026, 3, 1), tz=TZ)
    assert got == prague(2028, 2, 29, 12, 0)


def test_next_cron_run_accepts_a_naive_datetime():
    spec = parse_cron("0 9 * * *")
    got = next_cron_run(spec, datetime(2026, 7, 28, 8, 0), tz=TZ)
    assert got == prague(2026, 7, 28, 9, 0)


# =========================================================================== #
# 4. Scheduling
# =========================================================================== #


def test_interval_first_run_is_one_step_away():
    now = prague(2026, 7, 28, 10, 0)
    assert next_interval_run(interval_min=30, now=now, last_run_at=None) == now + timedelta(
        minutes=30
    )


def test_interval_continues_from_the_last_run():
    now = prague(2026, 7, 28, 10, 5)
    last = prague(2026, 7, 28, 10, 0)
    assert next_interval_run(interval_min=30, now=now, last_run_at=last) == prague(
        2026, 7, 28, 10, 30
    )


def test_interval_skips_missed_slots_instead_of_catching_up():
    """After a four-hour outage nobody wants twenty-four messages at once."""
    now = prague(2026, 7, 28, 14, 3)
    last = prague(2026, 7, 28, 10, 0)
    got = next_interval_run(interval_min=10, now=now, last_run_at=last)
    assert got == prague(2026, 7, 28, 14, 10)


def test_interval_below_the_floor_is_clamped():
    now = prague(2026, 7, 28, 10, 0)
    got = next_interval_run(interval_min=1, now=now, last_run_at=None)
    assert got == now + timedelta(minutes=MIN_INTERVAL_MIN)


def test_plan_once_returns_the_time_and_then_nothing():
    when = prague(2026, 8, 1, 18, 0)
    assert plan_next_run(kind="once", now=prague(2026, 7, 28), run_at=when) == (when, None)
    assert plan_next_run(kind="once", now=prague(2026, 7, 28), run_at=when, last_run_at=when) == (
        None,
        None,
    )


def test_plan_reports_missing_inputs_in_czech():
    for kwargs, needle in (
        ({"kind": "once"}, "čas odeslání"),
        ({"kind": "cron", "cron_expr": "blbost"}, "Cron"),
        ({"kind": "interval"}, "interval"),
        ({"kind": "interval", "interval_min": 1}, "Interval musí být"),
        ({"kind": "vlastní"}, "Neznámý druh"),
    ):
        when, error = plan_next_run(now=prague(2026, 7, 28), **kwargs)
        assert when is None
        assert error and needle in error


def test_plan_cron_uses_the_last_run_when_it_is_in_the_future():
    when, error = plan_next_run(
        kind="cron", cron_expr="0 9 * * *", now=prague(2026, 7, 28, 8, 0), tz=TZ
    )
    assert error is None
    assert when == prague(2026, 7, 28, 9, 0)


def test_plan_cron_reports_an_impossible_expression():
    when, error = plan_next_run(kind="cron", cron_expr="0 0 30 2 *", now=prague(2026, 1, 1))
    assert when is None
    assert "nikdy nenastane" in error


def test_stale_once_only_applies_to_unsent_one_shots():
    now = prague(2026, 7, 28, 12, 0)
    old = prague(2026, 7, 26, 12, 0)
    assert is_stale_once(kind="once", run_at=old, last_run_at=None, now=now) is True
    assert is_stale_once(kind="once", run_at=old, last_run_at=old, now=now) is False
    assert is_stale_once(kind="cron", run_at=old, last_run_at=None, now=now) is False
    assert (
        is_stale_once(kind="once", run_at=prague(2026, 7, 28, 11, 0), last_run_at=None, now=now)
        is False
    )


# =========================================================================== #
# 5. Queries
# =========================================================================== #


def test_queries_are_a_no_op_without_a_pool():
    async def run():
        assert await ScheduledMessagesQueries.fetch_active(None) == []
        assert await ScheduledMessagesQueries.counts(None) == {}
        assert (
            await ScheduledMessagesQueries.create(
                None, name="x", channel_id=1, payload={}, schedule_kind="once"
            )
            is None
        )
        # Writes must not crash even without a pool.
        await ScheduledMessagesQueries.set_next_run(None, 1, None)
        await ScheduledMessagesQueries.mark_sent(
            None, 1, sent_at=datetime.now(UTC), next_run_at=None
        )
        await ScheduledMessagesQueries.mark_failed(None, 1, "chyba")

    asyncio.run(run())


def test_create_rejects_an_unknown_kind():
    async def run():
        with pytest.raises(ValueError):
            await ScheduledMessagesQueries.create(
                None, name="x", channel_id=1, payload={}, schedule_kind="denne"
            )

    asyncio.run(run())


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"payload": '{"content": "ahoj"}'}, {"content": "ahoj"}),
        ({"payload": {"content": "ahoj"}}, {"content": "ahoj"}),
        ({"payload": "nevalidní json"}, {}),
        ({"payload": "[1,2]"}, {}),
        ({"payload": None}, {}),
    ],
)
def test_decode_always_yields_a_dict_payload(raw, expected):
    assert _decode(raw)["payload"] == expected


# =========================================================================== #
# 6. Cog
# =========================================================================== #


class _FakeResponse:
    def __init__(self, status):
        self.status = status
        self.reason = "fake"


class FakeMessage:
    def __init__(self, message_id=1):
        self.id = message_id
        self.reactions = []
        self.deleted = False

    async def add_reaction(self, emoji):
        self.reactions.append(emoji)

    async def delete(self):
        self.deleted = True


class FakeChannel(discord.abc.Messageable):
    def __init__(self, channel_id=42, guild=None):
        self.id = channel_id
        self.guild = guild
        self.sent = []

    async def _get_channel(self):  # pragma: no cover - required by the ABC
        return self

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        return FakeMessage(900 + len(self.sent))


class ForbiddenChannel(FakeChannel):
    async def send(self, **kwargs):
        raise discord.Forbidden(_FakeResponse(403), "no")


class FakeGuild:
    def __init__(self, name="VŠB-TUO Discord", member_count=2480):
        self.name = name
        self.member_count = member_count


class FakeBot:
    def __init__(self, channel=None):
        self.channel = channel
        self.user = None
        self.config = None

    def get_channel(self, _id):
        return self.channel

    async def fetch_channel(self, _id):
        if self.channel is None:
            raise discord.NotFound(_FakeResponse(404), "unknown channel")
        return self.channel


def make_cog(channel=None):
    cog = MessagesCog.__new__(MessagesCog)
    cog.bot = FakeBot(channel)
    cog.embed_logger = None
    cog.cfg = normalize_messages_config(MESSAGES_DEFAULTS)
    cog._reloads = 0
    cog._rules = []
    cog._rule_problems = []
    cog._cmds = {}
    cog._cmd_problems = []
    cog._kw_cooldown = {}
    cog._task = None
    cog.sent = cog.failed = 0
    return cog


def test_message_kwargs_builds_content_and_embed():
    spec = {"content": "ahoj", "embed": {"title": "T", "type": "rich"}}
    kwargs = message_kwargs(spec)
    assert kwargs["content"] == "ahoj"
    assert isinstance(kwargs["embed"], discord.Embed)
    assert message_kwargs({"content": "", "embed": None})["embed"] is None


def test_send_payload_validates_renders_and_prefixes():
    channel = FakeChannel(guild=FakeGuild())
    cog = make_cog(channel)

    async def run():
        return await cog.send_payload(
            channel,
            {"embed": {"title": "Vítej na {server}", "description": "Je nás {počet_členů}"}},
            where="msg-welcome",
            values=build_context(server="VŠB", member_count=2480),
            prefix="<@1>",
        )

    message, error, fatal = asyncio.run(run())
    assert error is None and fatal is False and message is not None
    sent = channel.sent[0]
    assert sent["content"] == "<@1>"
    assert sent["embed"].title == "Vítej na VŠB"
    assert sent["embed"].description == "Je nás 2\u00a0480"
    # Mass mentions are never sent, not even from text written by an admin.
    assert sent["allowed_mentions"].everyone is False


def test_send_payload_reports_a_broken_payload_as_fatal():
    channel = FakeChannel()
    cog = make_cog(channel)
    message, error, fatal = asyncio.run(
        cog.send_payload(channel, {"embed": {"title": "x" * 300}}, where="x")
    )
    assert message is None and fatal is True
    assert "256" in error
    assert channel.sent == []  # Discord was not even called


def test_send_payload_treats_a_discord_refusal_as_temporary():
    channel = ForbiddenChannel()
    cog = make_cog(channel)
    _, error, fatal = asyncio.run(cog.send_payload(channel, {"content": "x"}, where="x"))
    assert fatal is False
    assert "oprávnění" in error


def test_welcome_stays_silent_while_it_is_off():
    channel = FakeChannel()
    cog = make_cog(channel)
    member = type("M", (), {"bot": False, "guild": FakeGuild(), "mention": "<@1>", "id": 1})()
    asyncio.run(cog._maybe_greet(member, "welcome"))
    assert channel.sent == []


def test_welcome_active_needs_channel_and_flag():
    cog = make_cog()
    assert cog.welcome_active() is False
    cog.cfg = normalize_messages_config(
        {"welcome": {"enabled": True, "channel_id": 123, "replaces_poem": True}}
    )
    assert cog.welcome_active() is True
    cog.cfg = normalize_messages_config(
        {"welcome": {"enabled": True, "channel_id": 123, "replaces_poem": False}}
    )
    assert cog.welcome_active() is False


def test_keyword_cooldown_lets_the_first_through_only():
    cog = make_cog()
    assert cog._cooldown_ok("r", 1, 60, 1000.0) is True
    assert cog._cooldown_ok("r", 1, 60, 1030.0) is False
    assert cog._cooldown_ok("r", 1, 60, 1070.0) is True
    # Another channel has its own cooldown.
    assert cog._cooldown_ok("r", 2, 60, 1071.0) is True
    # A zero cooldown holds nothing back.
    assert cog._cooldown_ok("r", 1, 0, 1071.0) is True


def test_run_rule_reacts_and_replies():
    guild = FakeGuild()
    channel = FakeChannel(guild=guild)
    cog = make_cog(channel)
    rule = compile_keyword_rules(
        [
            {
                "id": "menza",
                "pattern": "menza",
                "reaction": "🍽️",
                "reply": {"content": "Ahoj {user}, menza je v budově A."},
            }
        ]
    )[0][0]
    message = FakeMessage()
    message.channel = channel
    message.guild = guild
    message.author = type("A", (), {"mention": "<@7>", "bot": False, "id": 7})()

    asyncio.run(cog._run_rule(rule, message))
    assert message.reactions == ["🍽️"]
    assert channel.sent[0]["content"] == "Ahoj <@7>, menza je v budově A."


# --------------------------------------------------------------------------- #
# Scheduled-message loop
# --------------------------------------------------------------------------- #


class Recorder:
    """Captures what the cog would write to `scheduled_messages`."""

    def __init__(self):
        self.next_run = []
        self.sent = []
        self.failed = []

    def install(self, monkeypatch):
        async def set_next_run(pool, row_id, next_run_at, *, error=None):
            self.next_run.append((row_id, next_run_at, error))

        async def mark_sent(pool, row_id, *, sent_at, next_run_at, disable=False):
            self.sent.append((row_id, sent_at, next_run_at, disable))

        async def mark_failed(pool, row_id, error, *, next_run_at=None, disable=False):
            self.failed.append((row_id, error, next_run_at, disable))

        monkeypatch.setattr(ScheduledMessagesQueries, "set_next_run", set_next_run)
        monkeypatch.setattr(ScheduledMessagesQueries, "mark_sent", mark_sent)
        monkeypatch.setattr(ScheduledMessagesQueries, "mark_failed", mark_failed)
        monkeypatch.setattr(
            "bot.cogs.messages_cog.database_service", type("S", (), {"pool": object()})()
        )


def sched_row(**over):
    row = {
        "id": 1,
        "name": "Připomínka",
        "channel_id": 42,
        "payload": {"content": "Ahoj {server}"},
        "schedule_kind": "cron",
        "run_at": None,
        "cron_expr": "0 9 * * *",
        "interval_min": None,
        "enabled": True,
        "last_run_at": None,
        "next_run_at": None,
    }
    row.update(over)
    return row


def test_a_freshly_planned_row_is_not_sent_in_the_same_pass(monkeypatch):
    """Saving a schedule on the web must not also send it."""
    rec = Recorder()
    rec.install(monkeypatch)
    channel = FakeChannel(guild=FakeGuild())
    cog = make_cog(channel)
    now = prague(2026, 7, 28, 8, 0)

    assert asyncio.run(cog.handle_scheduled(sched_row(), now)) is False
    assert channel.sent == []
    assert rec.next_run[0][1] == prague(2026, 7, 28, 9, 0)


def test_a_due_row_is_sent_and_replanned(monkeypatch):
    rec = Recorder()
    rec.install(monkeypatch)
    channel = FakeChannel(guild=FakeGuild(name="VŠB"))
    cog = make_cog(channel)
    now = prague(2026, 7, 28, 9, 0)
    row = sched_row(next_run_at=prague(2026, 7, 28, 9, 0))

    assert asyncio.run(cog.handle_scheduled(row, now)) is True
    assert channel.sent[0]["content"] == "Ahoj VŠB"
    row_id, _sent_at, next_at, disable = rec.sent[0]
    assert (row_id, disable) == (1, False)
    assert next_at == prague(2026, 7, 29, 9, 0)


def test_a_one_shot_is_disabled_after_sending(monkeypatch):
    rec = Recorder()
    rec.install(monkeypatch)
    channel = FakeChannel(guild=FakeGuild())
    cog = make_cog(channel)
    now = prague(2026, 7, 28, 9, 0)
    row = sched_row(
        schedule_kind="once",
        cron_expr=None,
        run_at=prague(2026, 7, 28, 8, 59),
        next_run_at=prague(2026, 7, 28, 8, 59),
    )

    assert asyncio.run(cog.handle_scheduled(row, now)) is True
    assert rec.sent[0][3] is True  # disable


def test_a_one_shot_whose_time_passed_long_ago_is_disabled(monkeypatch):
    rec = Recorder()
    rec.install(monkeypatch)
    cog = make_cog(FakeChannel())
    now = prague(2026, 7, 28, 12, 0)
    row = sched_row(schedule_kind="once", cron_expr=None, run_at=prague(2026, 7, 20, 12, 0))

    assert asyncio.run(cog.handle_scheduled(row, now)) is False
    assert rec.failed[0][3] is True
    assert "uplynul" in rec.failed[0][1]
    assert rec.sent == []


def test_a_broken_cron_disables_the_row_instead_of_looping(monkeypatch):
    rec = Recorder()
    rec.install(monkeypatch)
    cog = make_cog(FakeChannel())
    row = sched_row(cron_expr="každý den v devět")

    assert asyncio.run(cog.handle_scheduled(row, prague(2026, 7, 28))) is False
    assert rec.failed[0][3] is True
    assert "Cron" in rec.failed[0][1]


def test_a_missing_channel_is_retried_at_the_next_slot(monkeypatch):
    rec = Recorder()
    rec.install(monkeypatch)
    cog = make_cog(None)  # the bot finds no channel
    row = sched_row(next_run_at=prague(2026, 7, 28, 9, 0))

    assert asyncio.run(cog.handle_scheduled(row, prague(2026, 7, 28, 9, 0))) is False
    _row_id, error, next_at, disable = rec.failed[0]
    assert disable is False  # a deleted channel may come back
    assert next_at == prague(2026, 7, 29, 9, 0)
    assert "Kanál" in error


def test_a_broken_payload_disables_the_row(monkeypatch):
    rec = Recorder()
    rec.install(monkeypatch)
    channel = FakeChannel(guild=FakeGuild())
    cog = make_cog(channel)
    row = sched_row(payload={}, next_run_at=prague(2026, 7, 28, 9, 0))

    assert asyncio.run(cog.handle_scheduled(row, prague(2026, 7, 28, 9, 0))) is False
    assert rec.failed[0][3] is True
    assert channel.sent == []


def test_process_due_is_a_no_op_without_a_pool(monkeypatch):
    monkeypatch.setattr("bot.cogs.messages_cog.database_service", type("S", (), {"pool": None})())
    cog = make_cog(FakeChannel())
    assert asyncio.run(cog.process_due()) == 0


def test_process_due_never_lets_one_bad_row_kill_the_pass(monkeypatch):
    rec = Recorder()
    rec.install(monkeypatch)

    async def fake_active(pool, *, limit=50):
        return [sched_row(id=1, next_run_at=prague(2026, 7, 28, 9, 0)), sched_row(id=2)]

    monkeypatch.setattr(ScheduledMessagesQueries, "fetch_active", fake_active)

    channel = FakeChannel(guild=FakeGuild())
    cog = make_cog(channel)

    async def boom(row, now):
        if row["id"] == 1:
            raise RuntimeError("prasklo")
        return True

    cog.handle_scheduled = boom
    assert asyncio.run(cog.process_due()) == 1


# --------------------------------------------------------------------------- #
# Cog: automatic roles and `{role}`
# --------------------------------------------------------------------------- #


class _Member:
    def __init__(self, is_bot=False, roles=(), mention="<@1>"):
        self.bot = is_bot
        self.roles = list(roles)
        self.mention = mention


def _cog_with_autorole(**over):
    cog = make_cog()
    cfg = {"enabled": True, "role_ids": [1, 2], "bot_role_ids": [9]}
    cfg.update(over)
    cog.cfg = normalize_messages_config({"autorole": cfg})
    return cog


def test_autorole_list_depends_on_who_joined():
    cog = _cog_with_autorole()
    assert cog.autorole_ids_for(_Member()) == [1, 2]
    # `skip_bots` is a master switch, not a list filter.
    assert cog.autorole_ids_for(_Member(is_bot=True)) == []
    cog = _cog_with_autorole(skip_bots=False)
    assert cog.autorole_ids_for(_Member(is_bot=True)) == [9]


def test_member_values_fill_role_from_the_highest_real_role():
    cog = make_cog()
    member = _Member(roles=[_Role(1, "@everyone", 0, default=True), _Role(2, "Student", 4)])
    values = cog._member_values(member, FakeGuild())
    assert values["role"] == "Student"


def test_member_values_leave_role_out_for_a_brand_new_member():
    cog = make_cog()
    member = _Member(roles=[_Role(1, "@everyone", 0, default=True)])
    values = cog._member_values(member, FakeGuild())
    # The key is NOT there -> `{role}` stays literal in the text (§6, rule 1).
    assert "role" not in values
    assert render("Vítej mezi {role}", values) == "Vítej mezi {role}"


class FakeConfigService:
    """As much of BotConfigService as the migration needs."""

    def __init__(self, messages=None, ok=True):
        self.messages = messages or {}
        self.ok = ok
        self.patches = []

    def section(self, name):
        return self.messages if name == "messages" else {}

    async def patch_section(self, name, patch, *, updated_by="bot"):
        self.patches.append((name, patch, updated_by))
        if not self.ok:
            return False
        self.messages = {**self.messages, **patch}
        return True


def _install_legacy(monkeypatch, human, bots, cleared=None):
    from bot.database.queries.onboarding_extras_queries import OnboardingExtrasQueries

    async def fake_get(pool, guild_id, *, for_bots=False):
        return list(bots if for_bots else human)

    async def fake_set(pool, guild_id, role_ids, *, for_bots=False):
        if cleared is not None:
            cleared.append((for_bots, list(role_ids)))

    monkeypatch.setattr(OnboardingExtrasQueries, "get_autoroles", fake_get)
    monkeypatch.setattr(OnboardingExtrasQueries, "set_autoroles", fake_set)
    monkeypatch.setattr(
        "bot.cogs.messages_cog.database_service", type("S", (), {"pool": object()})()
    )


def _cog_for_migration():
    cog = make_cog()
    cog.bot.config = type("C", (), {"guild_id": 631124326522945546})()
    return cog


def test_migration_folds_the_old_table_into_the_config_and_empties_it(monkeypatch):
    cleared = []
    _install_legacy(monkeypatch, human=[11, 12], bots=[99], cleared=cleared)
    cog = _cog_for_migration()
    service = FakeConfigService({"autorole": {"role_ids": [11]}})

    assert asyncio.run(cog.migrate_legacy_autoroles(service)) is True
    name, patch, by = service.patches[0]
    assert name == "messages"
    assert patch["autorole"]["role_ids"] == [11, 12]
    assert patch["autorole"]["bot_role_ids"] == [99]
    assert patch["autorole"]["enabled"] is True
    assert by == "bot:migrace"
    # The empty table IS the "migrated" marker; otherwise the roles would come back.
    assert cleared == [(False, []), (True, [])]


def test_migration_does_nothing_when_the_old_table_is_empty(monkeypatch):
    cleared = []
    _install_legacy(monkeypatch, human=[], bots=[], cleared=cleared)
    cog = _cog_for_migration()
    service = FakeConfigService()
    assert asyncio.run(cog.migrate_legacy_autoroles(service)) is False
    assert service.patches == []
    assert cleared == []


def test_migration_keeps_the_old_table_when_the_config_write_fails(monkeypatch):
    cleared = []
    _install_legacy(monkeypatch, human=[7], bots=[], cleared=cleared)
    cog = _cog_for_migration()
    service = FakeConfigService(ok=False)
    assert asyncio.run(cog.migrate_legacy_autoroles(service)) is False
    # Nothing was deleted -> it is retried on the next startup.
    assert cleared == []


def test_migration_survives_a_broken_database(monkeypatch):
    from bot.database.queries.onboarding_extras_queries import OnboardingExtrasQueries

    async def boom(pool, guild_id, *, for_bots=False):
        raise RuntimeError("db down")

    monkeypatch.setattr(OnboardingExtrasQueries, "get_autoroles", boom)
    monkeypatch.setattr(
        "bot.cogs.messages_cog.database_service", type("S", (), {"pool": object()})()
    )
    cog = _cog_for_migration()
    assert asyncio.run(cog.migrate_legacy_autoroles(FakeConfigService())) is False


# --------------------------------------------------------------------------- #
# Custom commands (§7)
# --------------------------------------------------------------------------- #

from bot.utils.messages_config import (
    compile_command_rules,
    normalize_command_rule,
    parse_command_invocation,
    sanitize_command_prefix,
)


def test_command_prefix_falls_back_to_bang_on_garbage():
    assert sanitize_command_prefix("!") == "!"
    assert sanitize_command_prefix("??") == "??"
    assert sanitize_command_prefix("") == "!"
    assert sanitize_command_prefix("    ") == "!"
    assert sanitize_command_prefix("!!!!") == "!"  # over the limit of 3
    assert sanitize_command_prefix("@ ") == "!"
    assert sanitize_command_prefix("#") == "!"  # a channel mention is not a prefix


def test_command_rule_needs_id_name_and_reply():
    rule, err = normalize_command_rule({"id": "wifi", "reply": {"content": "Heslo: eduroam"}}, 0)
    assert err is None
    assert rule["name"] == "wifi"  # the name falls back to the id
    assert rule["reply"]["content"] == "Heslo: eduroam"

    _, err = normalize_command_rule({"id": "x", "reply": {}}, 0)
    assert "odpovědi" in err
    _, err = normalize_command_rule({"id": "", "reply": {"content": "a"}}, 0)
    assert "id" in err
    _, err = normalize_command_rule(
        {"id": "ok", "name": "Divné Jméno!", "reply": {"content": "a"}}, 0
    )
    assert "jméno" in err.lower()


def test_command_rule_strips_prefix_chars_from_name():
    rule, err = normalize_command_rule(
        {"id": "odkazy", "name": "!Odkazy", "reply": {"content": "a"}}, 0
    )
    assert err is None
    assert rule["name"] == "odkazy"


def test_compile_command_rules_dedups_ids_and_names():
    cmds, problems = compile_command_rules(
        [
            {"id": "a", "name": "wifi", "reply": {"content": "1"}},
            {"id": "a", "name": "jine", "reply": {"content": "2"}},  # duplicate id
            {"id": "b", "name": "wifi", "reply": {"content": "3"}},  # duplicate name
            {"id": "c", "name": "menza", "reply": {"content": "4"}},
        ]
    )
    assert set(cmds) == {"wifi", "menza"}
    assert cmds["wifi"]["id"] == "a"
    assert len(problems) == 2


def test_parse_command_invocation():
    assert parse_command_invocation("!wifi", "!") == ("wifi", "")
    assert parse_command_invocation("  !wifi   heslo eduroam ", "!") == ("wifi", "heslo eduroam")
    assert parse_command_invocation("!WIFI", "!") == ("wifi", "")
    assert parse_command_invocation("wifi", "!") is None
    assert parse_command_invocation("!", "!") is None
    assert parse_command_invocation("!@everyone", "!") is None
    assert parse_command_invocation(None, "!") is None
    assert parse_command_invocation("??pomoc", "??") == ("pomoc", "")


def _cog_with_commands(channel, rules, *, prefix="!"):
    cog = make_cog(channel)
    cog.cfg = normalize_messages_config(
        {**MESSAGES_DEFAULTS, "commands": {"enabled": True, "prefix": prefix, "rules": rules}}
    )
    cog._cmds, cog._cmd_problems = compile_command_rules(rules)
    return cog


def _fake_message(channel, guild, content):
    message = FakeMessage()
    message.channel = channel
    message.guild = guild
    message.content = content
    message.author = type("A", (), {"mention": "<@7>", "bot": False, "id": 7, "roles": []})()
    return message


def test_command_replies_with_args_substituted():
    guild = FakeGuild()
    channel = FakeChannel(guild=guild)
    cog = _cog_with_commands(
        channel,
        [{"id": "hledej", "reply": {"content": "{user} hledá: {args}"}}],
    )
    message = _fake_message(channel, guild, "!hledej skripta z matiky")
    handled = asyncio.run(cog._maybe_command(message))
    assert handled is True
    assert channel.sent[0]["content"] == "<@7> hledá: skripta z matiky"


def test_command_without_args_keeps_the_token_visible():
    guild = FakeGuild()
    channel = FakeChannel(guild=guild)
    cog = _cog_with_commands(channel, [{"id": "hledej", "reply": {"content": "Hledám: {args}"}}])
    message = _fake_message(channel, guild, "!hledej")
    assert asyncio.run(cog._maybe_command(message)) is True
    assert channel.sent[0]["content"] == "Hledám: {args}"


def test_unknown_command_is_not_handled_so_keywords_still_run():
    guild = FakeGuild()
    channel = FakeChannel(guild=guild)
    cog = _cog_with_commands(channel, [{"id": "wifi", "reply": {"content": "x"}}])
    message = _fake_message(channel, guild, "!neexistuje")
    assert asyncio.run(cog._maybe_command(message)) is False
    assert channel.sent == []


def test_command_deletes_invocation_when_asked():
    guild = FakeGuild()
    channel = FakeChannel(guild=guild)
    cog = _cog_with_commands(
        channel,
        [{"id": "anon", "reply": {"content": "ok"}, "delete_invocation": True}],
    )
    message = _fake_message(channel, guild, "!anon")
    asyncio.run(cog._maybe_command(message))
    assert message.deleted is True
    assert channel.sent[0]["content"] == "ok"


def test_command_cooldown_swallows_the_message_but_does_not_resend():
    guild = FakeGuild()
    channel = FakeChannel(guild=guild)
    cog = _cog_with_commands(
        channel, [{"id": "wifi", "reply": {"content": "x"}, "cooldown_sec": 60}]
    )
    m1 = _fake_message(channel, guild, "!wifi")
    m2 = _fake_message(channel, guild, "!wifi")
    assert asyncio.run(cog._maybe_command(m1)) is True
    assert asyncio.run(cog._maybe_command(m2)) is True  # handled, but without a reply
    assert len(channel.sent) == 1


def test_commands_config_normalizes_prefix_and_rules():
    cfg = normalize_messages_config({"commands": {"enabled": True, "prefix": "@x", "rules": "ne"}})
    assert cfg["commands"]["enabled"] is True
    assert cfg["commands"]["prefix"] == "!"
    assert cfg["commands"]["rules"] == []


def test_cooldown_does_not_swallow_right_after_host_boot():
    """Regression: the cooldown must not apply to a rule that was never used.

    `_cooldown_ok` compares `time.monotonic()` against a sentinel. When the
    sentinel was `0.0`, shortly after the machine started (when `monotonic()`
    returns a small number, because on Linux it counts from boot)
    `now - 0.0 < cooldown` evaluated as "cooldown running" even for the first
    use: for the first 60 s after a host restart the bot would silently swallow
    every command.

    Caught on a freshly booted CI runner where `monotonic()` was < 60.
    """
    guild = FakeGuild()
    channel = FakeChannel(guild=guild)
    cog = _cog_with_commands(channel, [{"id": "wifi", "reply": {"content": "x"}}])

    # now = 3 seconds since boot, cooldown 60 s, rule never used
    assert cog._cooldown_ok("cmd:wifi", channel.id, 60, 3.0) is True
    # and on the very next use the cooldown must apply
    assert cog._cooldown_ok("cmd:wifi", channel.id, 60, 4.0) is False
    # once it expires, it passes again
    assert cog._cooldown_ok("cmd:wifi", channel.id, 60, 70.0) is True


def test_an_interval_row_is_replanned_from_its_due_slot_without_drift(monkeypatch):
    rec = Recorder()
    rec.install(monkeypatch)
    channel = FakeChannel(guild=FakeGuild())
    cog = make_cog(channel)
    due = prague(2026, 7, 28, 9, 0)
    now = due + timedelta(seconds=25)  # the poll ran 25 s after the slot
    row = sched_row(
        schedule_kind="interval",
        cron_expr=None,
        interval_min=30,
        last_run_at=prague(2026, 7, 28, 8, 30),
        next_run_at=due,
    )

    assert asyncio.run(cog.handle_scheduled(row, now)) is True
    assert rec.sent[0][2] == prague(2026, 7, 28, 9, 30)


def test_send_payload_returns_a_triple_when_the_channel_is_a_honeypot(monkeypatch):
    import bot.cogs.messages_cog as mc

    monkeypatch.setattr(mc, "refuse_and_log", lambda *a, **k: True)
    channel = FakeChannel(guild=FakeGuild())
    cog = make_cog(channel)

    message, error, fatal = asyncio.run(cog.send_payload(channel, {"content": "x"}, where="x"))
    assert message is None and error and fatal is True
    assert channel.sent == []
