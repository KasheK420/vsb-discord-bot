"""
Unit tests for the standing VSB panels (bot.cogs.vsb_panels_cog).

These panels are published to a live 3000-member server, so a malformed
definition is not a stack trace in a log — it is a broken info board. Every
Discord structural limit that would be rejected at publish time is asserted
here instead.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_vsb_panels.py -v
"""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.vsb_panels_cog import (  # noqa: E402
    ALL_PANELS,
    GAMES_PANEL,
    PANELS_BY_KEY,
    STUDY_PANEL,
    Panel,
    RoleOption,
    SelectRow,
    build_embed,
    build_select_id,
    build_toggle_id,
    find_row,
    parse_select_id,
    parse_toggle_id,
    validate_panels,
)

# --------------------------------------------------------------------------- #
# The definitions themselves
# --------------------------------------------------------------------------- #


def test_shipped_panels_are_structurally_valid():
    assert validate_panels() == []


def test_panel_keys_are_unique():
    keys = [p.key for p in ALL_PANELS]
    assert len(keys) == len(set(keys))


def test_every_role_id_appears_only_once_across_all_panels():
    """
    A role offered by two different menus would fight over itself: picking it in
    one and not the other makes each menu's diff undo the other's.
    """
    seen: dict[int, str] = {}
    for panel in ALL_PANELS:
        options = [o for row in panel.rows for o in row.options] + list(panel.toggles)
        for o in options:
            assert (
                o.role_id not in seen
            ), f"role {o.role_id} je ve dvou panelech: {seen.get(o.role_id)} a {panel.key}"
            seen[o.role_id] = panel.key


def test_exclusive_menus_really_are_exclusive():
    """Faculty, year and study form must each allow at most one pick."""
    for row in STUDY_PANEL.rows:
        assert row.max_values == 1, f"{row.key} není exkluzivní"


def test_games_menus_allow_multiple_picks_up_to_their_option_count():
    for row in GAMES_PANEL.rows:
        assert row.max_values == len(row.options)


def test_year_labels_distinguish_bachelor_from_master():
    """
    The old bot had five buttons reading 1./2./3./1./2. "Ročník", separable only
    by emoji colour. Pin the fix so it cannot regress.
    """
    row = find_row("studium", "rocnik")
    labels = [o.label for o in row.options]
    assert len(labels) == len(set(labels)), f"duplicitní popisky ročníků: {labels}"
    assert sum("Bc." in x for x in labels) == 3
    assert sum("NMgr." in x for x in labels) == 2


def test_dropped_guild_wars_role_is_gone():
    """Role 889230788246269974 no longer exists on the guild."""
    all_ids = {o.role_id for p in ALL_PANELS for row in p.rows for o in row.options} | {
        o.role_id for p in ALL_PANELS for o in p.toggles
    }
    assert 889230788246269974 not in all_ids


def test_every_link_is_https():
    for panel in ALL_PANELS:
        for link in panel.links:
            assert link.url.startswith("https://"), link.url


def test_no_bitly_shorteners_survive():
    """Shorteners hide their destination and rot; the originals were replaced."""
    for panel in ALL_PANELS:
        for link in panel.links:
            assert "bit.ly" not in link.url


# --------------------------------------------------------------------------- #
# custom_id round-trips
# --------------------------------------------------------------------------- #


def test_select_id_round_trip():
    cid = build_select_id("studium", "fakulta")
    assert parse_select_id(cid) == ("studium", "fakulta")


def test_toggle_id_round_trip():
    cid = build_toggle_id("unlock", 895558055767457822)
    assert parse_toggle_id(cid) == ("unlock", 895558055767457822)


@pytest.mark.parametrize("bad", ["", "rr:1:2", "vsb:only_two", "vsb:a:b:c", "srm:123", "nonsense"])
def test_parse_select_id_rejects_foreign_ids(bad):
    assert parse_select_id(bad) is None


def test_parse_toggle_id_rejects_non_numeric_role():
    assert parse_toggle_id("vsbb:unlock:notanumber") is None


def test_custom_ids_carry_no_message_id():
    """
    The whole point of the design: ids are stable across reposts, so a panel can
    be deleted and published again without orphaning its buttons.
    """
    for panel in ALL_PANELS:
        for row in panel.rows:
            assert build_select_id(panel.key, row.key).count(":") == 2


def test_custom_ids_fit_discord_limit():
    for panel in ALL_PANELS:
        for row in panel.rows:
            assert len(build_select_id(panel.key, row.key)) <= 100
        for o in panel.toggles:
            assert len(build_toggle_id(panel.key, o.role_id)) <= 100


# --------------------------------------------------------------------------- #
# validate_panels catches real mistakes
# --------------------------------------------------------------------------- #


def _panel(**kw):
    base = {
        "key": "t",
        "channel_id": 1,
        "title": "t",
        "description": "d",
        "color": None,
    }
    base.update(kw)
    return Panel(**base)


def test_validator_flags_too_many_component_rows():
    rows = tuple(
        SelectRow(key=f"r{i}", placeholder="p", options=(RoleOption(i, "x"),)) for i in range(6)
    )
    assert any("řádků komponent" in p for p in validate_panels((_panel(rows=rows),)))


def test_validator_flags_empty_menu():
    row = SelectRow(key="r", placeholder="p", options=())
    assert any("žádné volby" in p for p in validate_panels((_panel(rows=(row,)),)))


def test_validator_flags_max_values_above_option_count():
    row = SelectRow(key="r", placeholder="p", options=(RoleOption(1, "a"),), max_values=3)
    assert any("max_values" in p for p in validate_panels((_panel(rows=(row,)),)))


def test_validator_flags_duplicate_row_keys():
    row = SelectRow(key="same", placeholder="p", options=(RoleOption(1, "a"),))
    other = SelectRow(key="same", placeholder="p", options=(RoleOption(2, "b"),))
    assert any("duplicitní" in p for p in validate_panels((_panel(rows=(row, other)),)))


def test_validator_flags_overlong_embed_field():
    assert any("znaků" in p for p in validate_panels((_panel(fields=(("n", "x" * 1100),)),)))


# --------------------------------------------------------------------------- #
# Embeds
# --------------------------------------------------------------------------- #


def test_embed_carries_the_marker_so_republish_can_find_it():
    for panel in ALL_PANELS:
        embed = build_embed(panel)
        assert panel.marker in (embed.footer.text or "")


def test_embeds_stay_within_discord_total_budget():
    for panel in ALL_PANELS:
        embed = build_embed(panel)
        total = (
            len(embed.title or "")
            + len(embed.description or "")
            + len(embed.footer.text or "")
            + sum(len(f.name) + len(f.value) for f in embed.fields)
        )
        assert total <= 6000, f"{panel.key}: {total} znaků"


def test_panels_by_key_covers_every_panel():
    assert set(PANELS_BY_KEY) == {p.key for p in ALL_PANELS}
