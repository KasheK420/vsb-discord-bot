"""
Unit tests for the Hall of Shame renderer (bot.services.shame_reporter).

These embeds quote text written by the person being moderated, which makes them
the one place in the bot where hostile input is rendered back into a staff-facing
record. The escaping tests below are the point of this file.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_shame_reporter.py -v
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.shame_reporter import (  # noqa: E402
    MAX_QUOTED_CONTENT,
    ShameAction,
    build_embed,
    quote_content,
)


class _FakeAsset:
    url = "https://example.invalid/avatar.png"


class _FakeUser:
    def __init__(self, uid=123, name="pachatel"):
        self.id = uid
        self._name = name
        self.mention = f"<@{uid}>"
        self.display_avatar = _FakeAsset()

    def __str__(self):
        return self._name


# --------------------------------------------------------------------------- #
# quote_content — hostile input handling
# --------------------------------------------------------------------------- #


def test_single_line_is_quoted():
    assert quote_content("ahoj") == "> ahoj"


def test_every_line_is_prefixed():
    """
    A multi-line message must not be able to escape the blockquote — otherwise
    the offender controls the layout of the record about them.
    """
    out = quote_content("prvni\ndruhy\ntreti")
    assert out.splitlines() == ["> prvni", "> druhy", "> treti"]


def test_blank_lines_stay_inside_the_quote():
    out = quote_content("a\n\nb")
    assert all(line.startswith(">") for line in out.splitlines())


def test_code_fences_are_neutralised():
    """```  in the content would otherwise break the embed's formatting."""
    out = quote_content("```py\nprint('x')\n```")
    assert "```" not in out.replace("`​``", "")


def test_empty_content_is_labelled():
    assert "bez textu" in quote_content("")
    assert "bez textu" in quote_content("   ")


def test_long_content_is_truncated_with_ellipsis():
    out = quote_content("x" * 5000)
    assert len(out) < MAX_QUOTED_CONTENT + 20
    assert "…" in out


def test_truncation_limit_is_configurable():
    assert quote_content("y" * 100, limit=20).count("y") <= 20


# --------------------------------------------------------------------------- #
# build_embed
# --------------------------------------------------------------------------- #


def _event(**kw):
    base = {
        "actor": _FakeUser(),
        "action": "Zpráva smazána",
        "rule": "Nástražná místnost",
        "channel_id": 999,
        "content": "spam spam spam",
    }
    base.update(kw)
    return ShameAction(**base)


def test_embed_contains_the_core_fields():
    e = build_embed(_event())
    names = [f.name for f in e.fields]
    assert "Kanál" in names
    assert "Uživatel" in names
    assert "Pravidlo" in names
    assert "Akce" in names


def test_field_order_mirrors_automod():
    """Rule before action, so entries scan the same way AutoMod's do."""
    names = [f.name for f in build_embed(_event()).fields]
    assert names.index("Pravidlo") < names.index("Akce")


def test_trigger_field_only_when_present():
    assert "Klíčové slovo" not in [f.name for f in build_embed(_event()).fields]
    with_kw = build_embed(_event(trigger="fucked"))
    assert "Klíčové slovo" in [f.name for f in with_kw.fields]


def test_moderator_shown_only_for_manual_actions():
    assert "Provedl" not in [f.name for f in build_embed(_event()).fields]
    manual = build_embed(_event(moderator=_FakeUser(456, "admin")))
    assert "Provedl" in [f.name for f in manual.fields]


def test_footer_identifies_us_not_discord():
    """
    The one thing the layout cannot copy is the OFFICIAL badge, so the footer
    has to say plainly who posted it.
    """
    e = build_embed(_event())
    assert "VŠB Bot" in (e.footer.text or "")


def test_severity_changes_colour():
    block = build_embed(_event(severity="block")).color
    warn = build_embed(_event(severity="warn")).color
    info = build_embed(_event(severity="info")).color
    assert len({block, warn, info}) == 3


def test_embed_stays_within_discord_budget():
    e = build_embed(_event(content="x" * 5000, reason="y" * 2000, rule="z" * 200))
    total = (
        len(e.description or "")
        + len(e.footer.text or "")
        + sum(len(f.name) + len(f.value) for f in e.fields)
    )
    assert total <= 6000
    for f in e.fields:
        assert len(f.value) <= 1024


def test_channelless_event_renders():
    e = build_embed(_event(channel_id=None))
    assert any(f.value == "—" for f in e.fields)
