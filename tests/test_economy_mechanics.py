"""
Unit tests for the configurable XP-collection mechanics
(``bot.utils.economy_logic``).

The whole point of this module is that NOTHING changes until somebody edits the
``economy`` section from the web, so the first and most important test here is
that the shipped defaults reproduce today's award exactly. The rest covers each
mechanic in isolation: cooldowns, the daily cap, diminishing returns, the length
bonus (and its anti-"aaaaa" cleaning), the reaction weight and the anti-abuse
gates.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_economy_mechanics.py -v
"""

import os
import sys
from datetime import UTC, datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.economy_logic import (
    ECONOMY_DEFAULTS,
    ActivityWindow,
    account_age_ok,
    build_economy_defaults,
    clamp_to_daily_cap,
    clean_text,
    compute_message_award,
    compute_reaction_award,
    diminishing_factor,
    effective_length,
    merge_economy,
    normalize_economy_config,
    normalize_steps,
    scale_award,
    scale_award_weighted,
    should_award_reaction,
)


def default_cfg():
    return normalize_economy_config({})


# --------------------------------------------------------------------------- #
# 0. The defaults ARE today's behaviour (the non-negotiable one)
# --------------------------------------------------------------------------- #


def test_defaults_reproduce_todays_award_exactly():
    cfg = default_cfg()
    assert compute_message_award("cokoliv", cfg) == {
        "xp": 5,
        "points": 1,
        "factor": 1.0,
        "bonus_xp": 0,
        "bonus_points": 0,
    }
    assert compute_reaction_award(cfg) == {"xp": 2, "points": 1, "weight": 1.0}
    assert cfg["message"]["cooldown_sec"] == 15
    assert cfg["reaction"]["cooldown_sec"] == 60
    assert cfg["daily_cap_xp"] == 500


def test_every_new_mechanic_is_off_by_default():
    cfg = default_cfg()
    assert cfg["diminishing"]["enabled"] is False
    assert cfg["length_bonus"]["enabled"] is False
    assert cfg["reaction"]["weight"] == 1.0
    assert cfg["reaction"]["min_account_age_days"] == 0
    assert cfg["reaction"]["ignore_bot_reactors"] is False


def test_defaults_are_idempotent_under_normalization():
    assert normalize_economy_config(ECONOMY_DEFAULTS) == normalize_economy_config({})


def test_length_bonus_is_inert_while_disabled_even_for_huge_messages():
    cfg = default_cfg()
    assert compute_message_award("x" * 5000, cfg)["xp"] == 5


def test_diminishing_is_inert_while_disabled_even_after_100_messages():
    cfg = default_cfg()
    assert compute_message_award("ahoj", cfg, recent_count=100)["xp"] == 5


# --------------------------------------------------------------------------- #
# 1. Config normalization / hardening against the web
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw",
    [None, "nonsense", 42, [], {"message": "nonsense"}, {"reaction": None}],
)
def test_normalize_never_raises_and_always_returns_full_config(raw):
    cfg = normalize_economy_config(raw)
    assert set(cfg) == {
        "enabled",
        "message",
        "reaction",
        "daily_cap_xp",
        "daily",
        "diminishing",
        "length_bonus",
    }
    assert cfg["message"]["xp"] == 5  # unusable input falls back to today


def test_normalize_clamps_absurd_values():
    cfg = normalize_economy_config(
        {
            "message": {"xp": 10**9, "points": -5, "cooldown_sec": -1},
            "reaction": {"weight": 999.0, "min_account_age_days": 10**6},
            "daily_cap_xp": -10,
        }
    )
    assert cfg["message"]["xp"] == 1000
    assert cfg["message"]["points"] == 0
    assert cfg["message"]["cooldown_sec"] == 0
    assert cfg["reaction"]["weight"] == 10.0
    assert cfg["reaction"]["min_account_age_days"] == 3650
    assert cfg["daily_cap_xp"] == 0


def test_normalize_partial_overlay_keeps_the_rest_of_the_defaults():
    cfg = normalize_economy_config({"reaction": {"weight": 2.0}})
    assert cfg["reaction"]["weight"] == 2.0
    assert cfg["reaction"]["xp"] == 2  # untouched
    assert cfg["message"]["xp"] == 5  # untouched


def test_normalize_accepts_string_booleans_from_a_form():
    cfg = normalize_economy_config({"length_bonus": {"enabled": "true"}})
    assert cfg["length_bonus"]["enabled"] is True


def test_bool_is_not_silently_read_as_a_number():
    cfg = normalize_economy_config({"message": {"xp": True}})
    assert cfg["message"]["xp"] == 5  # not 1


def test_normalize_steps_sorts_drops_garbage_and_caps_length():
    steps = normalize_steps(
        [
            {"after": 20, "factor": 0.25},
            {"after": 10, "factor": 0.5},
            {"after": 0, "factor": 0.9},  # dropped: after < 1
            "nonsense",  # dropped
            {"after": 5},  # dropped: no factor
        ],
        ECONOMY_DEFAULTS["diminishing"]["steps"],
    )
    assert steps == [{"after": 10, "factor": 0.5}, {"after": 20, "factor": 0.25}]


def test_normalize_steps_falls_back_when_everything_is_garbage():
    assert normalize_steps(["x"], ECONOMY_DEFAULTS["diminishing"]["steps"]) == [
        {"after": 10, "factor": 0.5},
        {"after": 20, "factor": 0.25},
    ]


def test_build_economy_defaults_reads_the_legacy_env_config():
    class FakeConfig:
        xp_enabled = True
        xp_per_message = 7
        points_per_message = 3
        xp_message_cooldown_sec = 30
        xp_per_reaction_received = 4
        points_per_reaction_received = 2
        xp_reaction_cooldown_sec = 90
        xp_daily_cap = 900

    cfg = build_economy_defaults(FakeConfig())
    assert cfg["message"] == {"xp": 7, "points": 3, "cooldown_sec": 30}
    assert cfg["reaction"]["xp"] == 4
    assert cfg["reaction"]["cooldown_sec"] == 90
    assert cfg["daily_cap_xp"] == 900


def test_build_economy_defaults_survives_a_config_object_without_the_attrs():
    class Empty:
        pass

    assert build_economy_defaults(Empty()) == normalize_economy_config({})


def test_daily_reward_is_configurable_and_keeps_todays_numbers():
    # TODO(config) from the first wave: three constants in the cog -> section `economy.daily`.
    cfg = normalize_economy_config({})
    assert cfg["daily"] == {"base": 100, "streak_bonus": 25, "cooldown_hours": 24}
    changed = normalize_economy_config({"daily": {"base": 250, "cooldown_hours": 12}})
    assert changed["daily"]["base"] == 250
    assert changed["daily"]["cooldown_hours"] == 12
    assert changed["daily"]["streak_bonus"] == 25  # keys not sent keep their default


def test_daily_cooldown_can_never_become_a_free_money_button():
    # Zero hours = "claim as often as you like"; the minimum is therefore one hour.
    assert (
        normalize_economy_config({"daily": {"cooldown_hours": 0}})["daily"]["cooldown_hours"] == 1
    )
    assert (
        normalize_economy_config({"daily": {"cooldown_hours": -5}})["daily"]["cooldown_hours"] == 1
    )
    assert normalize_economy_config({"daily": {"base": -1}})["daily"]["base"] == 0
    assert normalize_economy_config({"daily": {"base": 10**9}})["daily"]["base"] == 100_000


def test_daily_reward_still_takes_the_deployment_env_as_its_default():
    class FakeConfig:
        daily_reward_base = 500
        daily_reward_streak_bonus = 50
        daily_reward_cooldown_hours = 12

    cfg = build_economy_defaults(FakeConfig())
    assert cfg["daily"] == {"base": 500, "streak_bonus": 50, "cooldown_hours": 12}


def test_merge_economy_layers_the_overlay_over_the_env_base():
    base = normalize_economy_config({"message": {"xp": 7}, "daily_cap_xp": 900})
    merged = merge_economy(base, {"message": {"points": 4}})
    assert merged["message"] == {"xp": 7, "points": 4, "cooldown_sec": 15}
    assert merged["daily_cap_xp"] == 900  # env base survives


@pytest.mark.parametrize("overlay", [None, {}, "nonsense", 5])
def test_merge_economy_with_no_usable_overlay_is_exactly_the_base(overlay):
    """An overlay that never arrived must not reset an XP_PER_MESSAGE env var."""
    base = normalize_economy_config({"message": {"xp": 7}})
    assert merge_economy(base, overlay) == base


def test_merge_economy_still_clamps_hostile_overlay_values():
    base = normalize_economy_config({})
    assert merge_economy(base, {"message": {"xp": 10**9}})["message"]["xp"] == 1000


# --------------------------------------------------------------------------- #
# 2. Daily cap
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "xp,todays,cap,expected",
    [
        (5, 0, 500, 5),
        (5, 497, 500, 3),  # trimmed to the remainder
        (5, 500, 500, 0),  # cap reached
        (5, 600, 500, 0),  # over cap (manual adjust) -> never negative
        (5, 999, 0, 5),  # cap disabled
        (5, 0, -1, 5),  # nonsense cap == disabled
        (-3, 0, 500, 0),  # never negative
    ],
)
def test_clamp_to_daily_cap(xp, todays, cap, expected):
    assert clamp_to_daily_cap(xp, todays, cap) == expected


# --------------------------------------------------------------------------- #
# 3. Diminishing returns
# --------------------------------------------------------------------------- #

LADDER = [{"after": 10, "factor": 0.5}, {"after": 20, "factor": 0.25}]


@pytest.mark.parametrize(
    "count,factor",
    [
        (1, 1.0),
        (10, 1.0),  # the 10th message is still full
        (11, 0.5),  # "after 10" bites on the 11th
        (20, 0.5),
        (21, 0.25),  # last matching step wins
        (500, 0.25),
    ],
)
def test_diminishing_factor_ladder(count, factor):
    assert diminishing_factor(count, LADDER) == factor


def test_diminishing_factor_without_steps_is_neutral():
    assert diminishing_factor(999, []) == 1.0
    assert diminishing_factor(999, None) == 1.0


def test_diminishing_factor_ignores_malformed_steps():
    assert diminishing_factor(50, [{"after": "x"}, {"after": 10, "factor": 0.5}]) == 0.5


@pytest.mark.parametrize(
    "value,factor,expected",
    [
        (5, 1.0, 5),
        (5, 0.5, 2),  # floor
        (5, 0.25, 1),
        (1, 0.5, 1),  # never scaled down to zero while both are positive
        (0, 0.5, 0),
        (5, 0.0, 0),  # an explicit zero factor DOES zero the award
    ],
)
def test_scale_award(value, factor, expected):
    assert scale_award(value, factor) == expected


def test_message_award_applies_the_ladder():
    cfg = normalize_economy_config({"diminishing": {"enabled": True, "steps": LADDER}})
    assert compute_message_award("ahoj", cfg, recent_count=5)["xp"] == 5
    assert compute_message_award("ahoj", cfg, recent_count=11)["xp"] == 2
    assert compute_message_award("ahoj", cfg, recent_count=25)["xp"] == 1


def test_activity_window_counts_only_inside_the_window():
    window = ActivityWindow()
    base = 1_000_000.0
    for i in range(5):
        count = window.record(1, base + i, 600)
    assert count == 5
    # 11 minutes later everything before has fallen out of a 10-minute window.
    assert window.record(1, base + 660, 600) == 1


def test_activity_window_is_per_user():
    window = ActivityWindow()
    window.record(1, 100.0, 600)
    window.record(1, 101.0, 600)
    assert window.record(2, 102.0, 600) == 1


def test_activity_window_sweep_evicts_idle_users():
    window = ActivityWindow()
    window.record(1, 100.0, 600)
    window.record(2, 100.0, 600)
    assert len(window) == 2
    assert window.sweep(100.0 + 601, 600) == 2
    assert len(window) == 0


def test_activity_window_is_bounded_per_user():
    window = ActivityWindow(max_per_user=10)
    for i in range(100):
        window.record(1, 1000.0 + i, 10_000)
    assert window.count(1, 1100.0, 10_000) == 10


# --------------------------------------------------------------------------- #
# 4. Length bonus + text cleaning
# --------------------------------------------------------------------------- #


def test_clean_text_strips_urls_emoji_and_mentions():
    raw = "Ahoj <@123456789012345> mrkni na https://vsb.cz <:ekf:888178929691660298> 😀"
    assert clean_text(raw) == "Ahoj mrkni na"


def test_clean_text_collapses_repeated_characters():
    assert clean_text("aaaaaaaaaa") == "aa"
    assert effective_length("a" * 500) == 2


def test_clean_text_keeps_czech_diacritics_intact():
    text = "Příliš žluťoučký kůň úpěl ďábelské ódy"
    assert clean_text(text) == text


def test_clean_text_strips_code_fences():
    assert clean_text("kód: ```python\nprint(1)\n```") == "kód:"


def test_clean_text_handles_none():
    assert clean_text(None) == ""
    assert effective_length(None) == 0


def test_length_bonus_requires_real_content():
    cfg = normalize_economy_config(
        {"length_bonus": {"enabled": True, "min_chars": 100, "bonus_xp": 3}}
    )
    # 500 raw characters, but only 2 after cleaning -> no bonus.
    assert compute_message_award("a" * 500, cfg)["bonus_xp"] == 0
    long_real = "Tohle je opravdová dlouhá zpráva o studiu na fakultě. " * 3
    assert compute_message_award(long_real, cfg)["bonus_xp"] == 3
    assert compute_message_award(long_real, cfg)["xp"] == 8  # 5 base + 3 bonus


def test_length_bonus_is_added_after_the_diminishing_factor():
    cfg = normalize_economy_config(
        {
            "length_bonus": {"enabled": True, "min_chars": 10, "bonus_xp": 4},
            "diminishing": {"enabled": True, "steps": LADDER},
        }
    )
    award = compute_message_award("dostatečně dlouhá zpráva", cfg, recent_count=11)
    assert award["factor"] == 0.5
    assert award["xp"] == 2 + 4  # base halved, bonus intact


def test_length_bonus_can_grant_points_too():
    cfg = normalize_economy_config(
        {"length_bonus": {"enabled": True, "min_chars": 5, "bonus_points": 2}}
    )
    assert compute_message_award("dostatečně dlouhé", cfg)["points"] == 3


# --------------------------------------------------------------------------- #
# 5. Reaction weight
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "weight,xp",
    [(1.0, 2), (1.5, 3), (2.0, 4), (2.5, 5), (0.5, 1), (0.0, 0)],
)
def test_reaction_weight_multiplies_the_award(weight, xp):
    cfg = normalize_economy_config({"reaction": {"weight": weight}})
    assert compute_reaction_award(cfg)["xp"] == xp


def test_reaction_weight_can_make_a_reaction_worth_more_than_a_message():
    """The web design wants this; it must be a single switch, not a code change."""
    cfg = normalize_economy_config({"reaction": {"weight": 3.0}})
    assert compute_reaction_award(cfg)["xp"] > compute_message_award("ahoj", cfg)["xp"]


def test_scale_award_weighted_has_no_float_drift():
    assert scale_award_weighted(3, 1.1) == 3
    assert scale_award_weighted(2, 2.5) == 5
    assert scale_award_weighted(10, 0.3) == 3


# --------------------------------------------------------------------------- #
# 6. Anti-abuse gates
# --------------------------------------------------------------------------- #

NOW = datetime(2026, 7, 28, 12, 0, tzinfo=UTC)


def test_self_reactions_are_always_ignored():
    allowed, reason = should_award_reaction(
        default_cfg(), reactor_is_bot=False, reactor_id=1, author_id=1
    )
    assert (allowed, reason) == (False, "self")


def test_bot_reactors_are_allowed_by_default_but_gateable():
    cfg = default_cfg()
    assert should_award_reaction(cfg, reactor_is_bot=True, reactor_id=1, author_id=2)[0] is True
    gated = normalize_economy_config({"reaction": {"ignore_bot_reactors": True}})
    assert should_award_reaction(gated, reactor_is_bot=True, reactor_id=1, author_id=2) == (
        False,
        "bot",
    )


def test_account_age_gate_is_off_by_default():
    fresh = NOW - timedelta(hours=1)
    allowed, _ = should_award_reaction(
        default_cfg(),
        reactor_is_bot=False,
        reactor_id=1,
        author_id=2,
        reactor_created_at=fresh,
        now=NOW,
    )
    assert allowed is True


def test_account_age_gate_blocks_fresh_alts_when_enabled():
    cfg = normalize_economy_config({"reaction": {"min_account_age_days": 7}})
    fresh = NOW - timedelta(days=2)
    old = NOW - timedelta(days=400)
    assert should_award_reaction(
        cfg, reactor_is_bot=False, reactor_id=1, author_id=2, reactor_created_at=fresh, now=NOW
    ) == (False, "young_account")
    assert should_award_reaction(
        cfg, reactor_is_bot=False, reactor_id=1, author_id=2, reactor_created_at=old, now=NOW
    ) == (True, "")


@pytest.mark.parametrize(
    "created_at,now,min_days,expected",
    [
        (NOW - timedelta(days=10), NOW, 7, True),
        (NOW - timedelta(days=7), NOW, 7, True),  # exactly on the boundary
        (NOW - timedelta(days=6), NOW, 7, False),
        (None, NOW, 7, True),  # unknown age must not silently punish
        (NOW, None, 7, True),
        (NOW, NOW, 0, True),  # disabled
        (NOW, NOW, "x", True),  # garbage == disabled
    ],
)
def test_account_age_ok(created_at, now, min_days, expected):
    assert account_age_ok(created_at, now, min_days) is expected


# --------------------------------------------------------------------------- #
# 7. Cog wiring — the overlay actually reaches the award path
# --------------------------------------------------------------------------- #


class FakeConfigService:
    """Just enough of BotConfigService for the cog's refresh check."""

    def __init__(self, economy=None):
        self.reloads = 1
        self._economy = economy or {}
        self.registered = {}

    def section(self, name):
        return self._economy if name == "economy" else {}

    def register_defaults(self, name, values):
        self.registered[name] = values

    def bump(self, economy):
        self._economy = economy
        self.reloads += 1


def bare_cog(base=None):
    """EconomyCog with state only — no bot, no gateway, no DB."""
    from bot.cogs.economy_cog import EconomyCog

    cog = EconomyCog.__new__(EconomyCog)
    cog.base_economy = base or normalize_economy_config({})
    cog.econ = normalize_economy_config(cog.base_economy)
    cog._econ_reloads = -1
    cog._activity = ActivityWindow()
    cog._last_msg_ts = {}
    cog._last_rx_ts = {}
    cog._sweep_every = 512
    cog._sweep_counter = 0
    cog._apply_econ()
    return cog


def patch_service(monkeypatch, service):
    import bot.services.bot_config_service as mod

    monkeypatch.setattr(mod, "get_config_service", lambda: service)


def test_apply_econ_mirrors_the_config_onto_the_cog_attributes():
    cog = bare_cog()
    assert (cog.cooldown, cog.reaction_cooldown, cog.daily_cap) == (15, 60, 500)
    assert (cog.xp_msg, cog.pt_msg, cog.xp_rx, cog.pt_rx) == (5, 1, 2, 1)
    assert cog.enabled is True


def test_refresh_picks_up_a_new_overlay(monkeypatch):
    service = FakeConfigService({"message": {"xp": 9, "cooldown_sec": 30}, "daily_cap_xp": 0})
    patch_service(monkeypatch, service)
    cog = bare_cog()
    cog._refresh_econ()
    assert cog.xp_msg == 9
    assert cog.cooldown == 30
    assert cog.daily_cap == 0
    assert cog.pt_msg == 1  # untouched key kept its default


def test_refresh_is_a_no_op_while_the_reload_counter_stands_still(monkeypatch):
    service = FakeConfigService({"message": {"xp": 9}})
    patch_service(monkeypatch, service)
    cog = bare_cog()
    cog._refresh_econ()
    assert cog.xp_msg == 9
    service._economy = {"message": {"xp": 42}}  # changed WITHOUT a reload
    cog._refresh_econ()
    assert cog.xp_msg == 9
    service.bump({"message": {"xp": 42}})
    cog._refresh_econ()
    assert cog.xp_msg == 42


def test_refresh_without_a_config_service_keeps_the_current_config(monkeypatch):
    patch_service(monkeypatch, None)
    cog = bare_cog()
    cog._refresh_econ()
    assert cog.xp_msg == 5


def test_refresh_survives_a_broken_config_service(monkeypatch):
    class Broken:
        @property
        def reloads(self):
            raise RuntimeError("db down")

    patch_service(monkeypatch, Broken())
    cog = bare_cog()
    cog._refresh_econ()  # must not raise
    assert cog.xp_msg == 5


def test_disabling_the_economy_from_the_web_flips_the_enabled_flag(monkeypatch):
    service = FakeConfigService({"enabled": False})
    patch_service(monkeypatch, service)
    cog = bare_cog()
    cog._refresh_econ()
    assert cog.enabled is False


def test_sweep_also_prunes_the_activity_window(monkeypatch):
    import time as _time

    cog = bare_cog()
    cog._sweep_every = 2
    base = 1_000_000.0
    cog._activity.record(1, base - 10_000, 600)
    monkeypatch.setattr(_time, "time", lambda: base)
    cog._maybe_sweep_cooldowns()
    cog._maybe_sweep_cooldowns()
    assert len(cog._activity) == 0
