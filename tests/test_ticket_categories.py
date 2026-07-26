"""
Unit tests for the ticket form's category definitions (bot.cogs.ticket_cog).

The categories drive a Discord select menu and a modal, both of which have hard
limits that fail at interaction time rather than at import — i.e. in front of a
student trying to ask for help. These assertions move that failure to CI.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_ticket_categories.py -v
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.ticket_cog import (  # noqa: E402
    CATEGORIES_BY_KEY,
    PANEL_MARKER,
    TICKET_CATEGORIES,
)

# Discord's documented limits for the components these feed.
MAX_SELECT_OPTIONS = 25
MAX_OPTION_LABEL = 100
MAX_OPTION_DESCRIPTION = 100
MAX_MODAL_TITLE = 45
MAX_PLACEHOLDER = 100


def test_categories_fit_a_select_menu():
    assert 0 < len(TICKET_CATEGORIES) <= MAX_SELECT_OPTIONS


def test_keys_are_unique():
    keys = [c.key for c in TICKET_CATEGORIES]
    assert len(keys) == len(set(keys))


def test_lookup_covers_every_category():
    assert set(CATEGORIES_BY_KEY) == {c.key for c in TICKET_CATEGORIES}


def test_labels_and_descriptions_fit():
    for c in TICKET_CATEGORIES:
        assert len(c.label) <= MAX_OPTION_LABEL, c.key
        assert len(c.description) <= MAX_OPTION_DESCRIPTION, c.key


def test_modal_title_fits():
    """
    The modal title is "<emoji> <label>"; Discord rejects anything over 45
    characters, and the code truncates — this keeps it from silently clipping.
    """
    for c in TICKET_CATEGORIES:
        assert len(f"{c.emoji} {c.label}") <= MAX_MODAL_TITLE, c.key


def test_prompts_fit_the_placeholder():
    for c in TICKET_CATEGORIES:
        assert len(c.prompt) <= MAX_PLACEHOLDER, c.key


def test_every_category_has_a_real_prompt():
    """A generic prompt defeats the point of asking for a category at all."""
    for c in TICKET_CATEGORIES:
        assert c.prompt.strip()
        assert c.prompt.endswith(("?", ".")), c.key


def test_fallback_category_exists():
    """
    Both the "don't know where this goes" button and the legacy panel button
    resolve to this key; without it they would raise on click.
    """
    assert "jine" in CATEGORIES_BY_KEY


def test_every_category_has_an_emoji():
    for c in TICKET_CATEGORIES:
        assert c.emoji.strip()


def test_panel_marker_is_versioned():
    """
    Republishing finds our panel by this marker. It has to be distinctive
    enough not to collide with another cog's footer.
    """
    assert "ticket" in PANEL_MARKER
    assert PANEL_MARKER.startswith("vsb-")
