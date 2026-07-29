"""
Unit tests for the web-authored panel pipeline:

  * ``bot.utils.panel_payload``          — payload validation against every
                                            Discord structural limit,
  * ``bot.database.queries.panel_publish_queries`` — pool-less safety + decoding,
  * ``bot.cogs.web_panels_cog``          — view construction, persistence and
                                            the queue loop's failure handling.

These panels are published to a live 3000-member server by a browser editor, so
a payload nobody validated is a 400 from Discord and a dead loop. Every limit is
asserted here instead.

Run from repo root:
    .venv/Scripts/python.exe -m pytest tests/test_web_panels.py -v
"""

import asyncio
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import discord  # noqa: E402

from bot.cogs.web_panels_cog import (  # noqa: E402
    WebPanelsCog,
    WebPanelView,
    build_message_kwargs,
)
from bot.database.queries.panel_publish_queries import (  # noqa: E402
    VALID_ACTIONS,
    VALID_STATUS,
    PanelPublishQueries,
    _decode,
)
from bot.utils.panel_payload import (  # noqa: E402
    MAX_CUSTOM_ID,
    build_component_id,
    describe_errors,
    find_component,
    parse_color,
    parse_component_id,
    validate_payload,
)

# --------------------------------------------------------------------------- #
# Fixtures / helpers
# --------------------------------------------------------------------------- #


def minimal_payload(**over):
    payload = {
        "panel_id": "test-panel",
        "embed": {"title": "Nadpis", "description": "Popis"},
    }
    payload.update(over)
    return payload


def role_button_row(key="unlock", role_id=895558055767457822):
    return {
        "type": "buttons",
        "buttons": [
            {
                "key": key,
                "label": "Odemknout",
                "emoji": "🔞",
                "style": "success",
                "action": "toggle_role",
                "role_id": role_id,
            }
        ],
    }


def select_row(key="fakulta", count=3):
    return {
        "type": "select",
        "key": key,
        "placeholder": "Vyber fakultu…",
        "min_values": 0,
        "max_values": 1,
        "action": "set_roles",
        "options": [
            {"label": f"F{i}", "role_id": 700000000000000000 + i, "description": f"Fakulta {i}"}
            for i in range(count)
        ],
    }


# --------------------------------------------------------------------------- #
# 1. custom_id
# --------------------------------------------------------------------------- #


def test_custom_id_roundtrip():
    cid = build_component_id("hry-2026", "fps")
    assert cid == "vsb:web:hry-2026:fps"
    assert parse_component_id(cid) == ("hry-2026", "fps")


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "vsb:studium:fakulta",  # the hand-written panels' 3-segment id
        "vsbb:unlock:123",
        "vsb:web:panel",  # missing key
        "vsb:web::key",  # empty panel id
        "vsb:web:panel:",  # empty key
        "vsb:web:a:b:c",  # too many segments
    ],
)
def test_parse_component_id_rejects_foreign_ids(bad):
    assert parse_component_id(bad) is None


def test_custom_id_never_exceeds_the_discord_limit():
    spec, errors = validate_payload(
        minimal_payload(panel_id="p" * 40, components=[role_button_row(key="k" * 40)])
    )
    assert errors == []
    assert len(spec["rows"][0]["buttons"][0]["custom_id"]) <= MAX_CUSTOM_ID


def test_web_ids_cannot_collide_with_the_standing_panels():
    """A four-segment id must be invisible to vsb_panels_cog's parsers."""
    from bot.cogs.vsb_panels_cog import parse_select_id, parse_toggle_id

    cid = build_component_id("studium", "fakulta")
    assert parse_select_id(cid) is None
    assert parse_toggle_id(cid) is None


# --------------------------------------------------------------------------- #
# 2. Payload validation — happy paths
# --------------------------------------------------------------------------- #


def test_minimal_embed_payload_is_accepted():
    spec, errors = validate_payload(minimal_payload())
    assert errors == []
    assert spec["panel_id"] == "test-panel"
    assert spec["embed"]["title"] == "Nadpis"
    assert spec["embed"]["type"] == "rich"
    assert spec["rows"] == []


def test_content_only_payload_is_accepted():
    spec, errors = validate_payload({"panel_id": "p", "content": "jen text"})
    assert errors == []
    assert spec["content"] == "jen text"
    assert spec["embed"] is None


def test_full_payload_with_all_embed_parts():
    spec, errors = validate_payload(
        {
            "panel_id": "plny",
            "embed": {
                "title": "T",
                "description": "D",
                "url": "https://vsb.cz",
                "color": "#5865F2",
                "timestamp": "2026-07-28T10:00:00Z",
                "author": {
                    "name": "VŠB",
                    "url": "https://vsb.cz",
                    "icon_url": "https://x.cz/i.png",
                },
                "footer": {"text": "pata", "icon_url": "https://x.cz/f.png"},
                "image": "https://x.cz/img.png",
                "thumbnail": {"url": "https://x.cz/t.png"},
                "fields": [{"name": "A", "value": "B", "inline": True}],
            },
        }
    )
    assert errors == []
    assert spec["embed"]["color"] == 0x5865F2
    assert spec["embed"]["author"]["name"] == "VŠB"
    assert spec["embed"]["footer"] == {"text": "pata", "icon_url": "https://x.cz/f.png"}
    assert spec["embed"]["image"] == {"url": "https://x.cz/img.png"}
    assert spec["embed"]["fields"][0]["inline"] is True


def test_five_rows_of_five_buttons_is_the_maximum_and_is_accepted():
    rows = [
        {
            "type": "buttons",
            "buttons": [
                {"key": f"r{r}b{b}", "label": "x", "role_id": 1000 + r * 10 + b} for b in range(5)
            ],
        }
        for r in range(5)
    ]
    spec, errors = validate_payload(minimal_payload(components=rows))
    assert errors == []
    assert len(spec["rows"]) == 5


def test_link_buttons_need_no_key_and_stay_persistent():
    spec, errors = validate_payload(
        minimal_payload(
            components=[
                {
                    "type": "buttons",
                    "buttons": [{"label": "Mapa", "url": "https://mapy.vsb.cz/maps/"}],
                }
            ]
        )
    )
    assert errors == []
    assert spec["rows"][0]["buttons"][0]["kind"] == "link"
    assert WebPanelView(spec).is_persistent() is True


def test_row_type_is_inferred_from_options_when_omitted():
    row = select_row()
    row.pop("type")
    spec, errors = validate_payload(minimal_payload(components=[row]))
    assert errors == []
    assert spec["rows"][0]["type"] == "select"


# --------------------------------------------------------------------------- #
# 3. Payload validation — every Discord limit
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "embed,fragment",
    [
        ({"title": "x" * 257, "description": "d"}, "embed.title"),
        ({"description": "x" * 4097}, "embed.description"),
        ({"description": "d", "fields": [{"name": "n", "value": "v"}] * 26}, "embed.fields"),
        (
            {"description": "d", "fields": [{"name": "n", "value": "x" * 1025}]},
            "embed.fields[0].value",
        ),
        ({"description": "d", "fields": [{"name": "x" * 257, "value": "v"}]}, "fields[0].name"),
        ({"description": "d", "footer": {"text": "x" * 2049}}, "embed.footer.text"),
        ({"description": "d", "author": {"name": "x" * 257}}, "embed.author.name"),
        ({"description": "d", "url": "javascript:alert(1)"}, "embed.url"),
        ({"description": "d", "image": "ftp://x/y.png"}, "embed.image"),
        ({"description": "d", "color": "modrá"}, "embed.color"),
        # Discord vrací URL_TYPE_INVALID_URL (ověřeno proti API 2026-07-29):
        # hostitel musí být tečkovaná doména bez podtržítek a mezer.
        ({"description": "d", "url": "HTTP://ASDSAD"}, "embed.url"),
        ({"description": "d", "url": "http://asdsad"}, "embed.url"),
        ({"description": "d", "url": "http://as_d.cz"}, "embed.url"),
        ({"description": "d", "url": "https://a.cz/x y"}, "embed.url"),
    ],
)
def test_embed_limits_are_rejected_with_a_readable_message(embed, fragment):
    spec, errors = validate_payload(minimal_payload(embed=embed))
    assert spec is None
    assert any(fragment in e for e in errors), errors


@pytest.mark.parametrize(
    "url",
    [
        "http://asdsad.cz",
        "HTTP://ASDSAD.CZ",  # velikost písmen Discordu nevadí (ověřeno proti API)
        "https://vsb.cz:8443/cesta?q=1",
        "https://vsb-discord.cz/č",  # diakritika v cestě projde, v doméně by ne
    ],
)
def test_embed_urls_discord_accepts_are_accepted(url):
    spec, errors = validate_payload(minimal_payload(embed={"description": "d", "url": url}))
    assert errors == []
    assert spec["embed"]["url"] == url


def test_embed_total_character_budget_is_enforced():
    spec, errors = validate_payload(
        minimal_payload(
            embed={
                "title": "t" * 250,
                "description": "d" * 4000,
                "fields": [{"name": "n" * 200, "value": "v" * 1000} for _ in range(2)],
            }
        )
    )
    assert spec is None
    assert any("6000" in e for e in errors), errors


def test_six_component_rows_are_rejected():
    rows = [role_button_row(key=f"k{i}") for i in range(6)]
    spec, errors = validate_payload(minimal_payload(components=rows))
    assert spec is None
    assert any("řádků (max 5)" in e for e in errors), errors


def test_six_buttons_in_one_row_are_rejected():
    row = {
        "type": "buttons",
        "buttons": [{"key": f"b{i}", "label": "x", "role_id": 100 + i} for i in range(6)],
    }
    spec, errors = validate_payload(minimal_payload(components=[row]))
    assert spec is None
    assert any("tlačítek v řádku" in e for e in errors), errors


def test_twenty_six_select_options_are_rejected():
    spec, errors = validate_payload(minimal_payload(components=[select_row(count=26)]))
    assert spec is None
    assert any("voleb (max 25)" in e for e in errors), errors


def test_select_min_max_values_must_be_consistent():
    row = select_row(count=3)
    row["min_values"] = 3
    row["max_values"] = 1
    spec, errors = validate_payload(minimal_payload(components=[row]))
    assert spec is None
    assert any("min_values" in e for e in errors), errors


def test_select_max_values_cannot_exceed_the_option_count():
    row = select_row(count=2)
    row["max_values"] = 5
    spec, errors = validate_payload(minimal_payload(components=[row]))
    assert spec is None
    assert any("max_values" in e for e in errors), errors


@pytest.mark.parametrize(
    "payload,fragment",
    [
        ("not a dict", "payload"),
        ({}, "panel_id"),
        ({"panel_id": "Velké Písmeno", "content": "x"}, "panel_id"),
        ({"panel_id": "p"}, "'embed' nebo 'content'"),
        ({"panel_id": "p", "content": "x" * 2001}, "content"),
        ({"panel_id": "p", "embed": {"title": ""}}, "embed"),
    ],
)
def test_top_level_validation(payload, fragment):
    spec, errors = validate_payload(payload)
    assert spec is None
    assert any(fragment in e for e in errors), errors


def test_duplicate_component_keys_are_rejected():
    spec, errors = validate_payload(
        minimal_payload(components=[role_button_row(key="same"), select_row(key="same")])
    )
    assert spec is None
    assert any("duplicitní" in e for e in errors), errors


def test_role_button_without_role_id_is_rejected():
    row = role_button_row()
    del row["buttons"][0]["role_id"]
    spec, errors = validate_payload(minimal_payload(components=[row]))
    assert spec is None
    assert any("role_id" in e for e in errors), errors


def test_unknown_action_is_rejected():
    row = role_button_row()
    row["buttons"][0]["action"] = "ban_user"
    spec, errors = validate_payload(minimal_payload(components=[row]))
    assert spec is None
    assert any("action" in e for e in errors), errors


def test_role_ids_may_arrive_as_strings():
    row = role_button_row()
    row["buttons"][0]["role_id"] = "895558055767457822"
    spec, errors = validate_payload(minimal_payload(components=[row]))
    assert errors == []
    assert spec["rows"][0]["buttons"][0]["role_id"] == 895558055767457822


def test_the_same_role_twice_in_one_select_is_rejected():
    row = select_row(count=2)
    row["options"][1]["role_id"] = row["options"][0]["role_id"]
    spec, errors = validate_payload(minimal_payload(components=[row]))
    assert spec is None
    assert any("dvakrát" in e for e in errors), errors


@pytest.mark.parametrize(
    "value,expected",
    [(0x5865F2, 0x5865F2), ("#5865F2", 0x5865F2), ("5865f2", 0x5865F2), (-1, None), (True, None)],
)
def test_parse_color(value, expected):
    assert parse_color(value) == expected


def test_validate_payload_never_raises_on_hostile_input():
    for hostile in [None, [], 0, {"panel_id": "p", "components": "x"}, {"components": [None]}]:
        spec, errors = validate_payload(hostile)
        assert spec is None
        assert errors


def test_describe_errors_is_bounded_and_readable():
    text = describe_errors([f"chyba {i}" for i in range(30)], limit=3)
    assert text.startswith("chyba 0; chyba 1; chyba 2")
    assert "a další 27" in text
    assert len(text) <= 1000


def test_find_component_locates_buttons_and_selects():
    spec, _ = validate_payload(
        minimal_payload(components=[role_button_row(key="unlock"), select_row(key="fakulta")])
    )
    assert find_component(spec, "unlock")["role_id"] == 895558055767457822
    assert find_component(spec, "fakulta")["type"] == "select"
    assert find_component(spec, "nope") is None


# --------------------------------------------------------------------------- #
# 4. View construction / persistence
# --------------------------------------------------------------------------- #


def test_view_is_persistent_and_carries_the_right_custom_ids():
    spec, errors = validate_payload(
        minimal_payload(components=[role_button_row(key="unlock"), select_row(key="fakulta")])
    )
    assert errors == []
    view = WebPanelView(spec)
    assert view.timeout is None
    assert view.is_persistent() is True
    ids = {item.custom_id for item in view.children}
    assert ids == {"vsb:web:test-panel:unlock", "vsb:web:test-panel:fakulta"}


def test_view_rows_match_the_payload_rows():
    spec, _ = validate_payload(
        minimal_payload(components=[role_button_row(key="a"), select_row(key="b")])
    )
    view = WebPanelView(spec)
    assert [item.row for item in view.children] == [0, 1]


def test_build_message_kwargs_produces_a_real_embed():
    spec, _ = validate_payload(minimal_payload(components=[select_row()]))
    kwargs = build_message_kwargs(spec)
    assert isinstance(kwargs["embed"], discord.Embed)
    assert kwargs["embed"].title == "Nadpis"
    assert isinstance(kwargs["view"], WebPanelView)
    assert kwargs["content"] is None


def test_select_options_carry_role_ids_as_values():
    spec, _ = validate_payload(minimal_payload(components=[select_row(count=3)]))
    select = WebPanelView(spec).children[0]
    assert [o.value for o in select.options] == [
        "700000000000000000",
        "700000000000000001",
        "700000000000000002",
    ]


# --------------------------------------------------------------------------- #
# 5. Queries — pool-less safety and decoding
# --------------------------------------------------------------------------- #


def test_queries_are_no_ops_without_a_pool():
    async def run():
        assert await PanelPublishQueries.ensure_schema(None) is None
        assert await PanelPublishQueries.enqueue(None, channel_id=1, payload={}) is None
        assert await PanelPublishQueries.fetch_pending(None) == []
        assert await PanelPublishQueries.load_live_panels(None) == []
        assert await PanelPublishQueries.get(None, 1) is None
        assert await PanelPublishQueries.counts(None) == {}
        assert await PanelPublishQueries.mark_done(None, 1, result_message_id=2) is None
        assert await PanelPublishQueries.mark_failed(None, 1, "x") is None

    asyncio.run(run())


def test_enqueue_rejects_an_unknown_action():
    async def run():
        with pytest.raises(ValueError):
            await PanelPublishQueries.enqueue(None, channel_id=1, payload={}, action="nuke")

    asyncio.run(run())


def test_contract_vocabulary_matches_the_ddl_check_constraints():
    assert VALID_ACTIONS == ("publish", "update", "unpublish")
    assert VALID_STATUS == ("pending", "done", "failed")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ({"payload": {"a": 1}}, {"a": 1}),
        ({"payload": '{"a": 1}'}, {"a": 1}),
        ({"payload": "not json"}, {}),
        ({"payload": "[1,2]"}, {}),  # a JSON scalar/array is not a payload
        ({"payload": None}, {}),
    ],
)
def test_decode_always_yields_a_dict_payload(raw, expected):
    assert _decode(raw)["payload"] == expected


# --------------------------------------------------------------------------- #
# 6. The queue loop
# --------------------------------------------------------------------------- #


class FakeMessage:
    def __init__(self, message_id):
        self.id = message_id
        self.edited = None
        self.deleted = False

    async def edit(self, **kwargs):
        self.edited = kwargs

    async def delete(self):
        self.deleted = True


class FakeChannel(discord.abc.Messageable):
    def __init__(self):
        self.sent = []
        self.messages = {}

    async def _get_channel(self):  # pragma: no cover - required by the ABC
        return self

    async def send(self, **kwargs):
        msg = FakeMessage(555000 + len(self.sent))
        self.sent.append(kwargs)
        self.messages[msg.id] = msg
        return msg

    async def fetch_message(self, message_id):
        if message_id not in self.messages:
            raise discord.NotFound(_FakeResponse(404), "unknown message")
        return self.messages[message_id]


class _FakeResponse:
    def __init__(self, status):
        self.status = status
        self.reason = "fake"


class FakeBot:
    def __init__(self, channel=None):
        self.channel = channel
        self.views = []

    def get_channel(self, _id):
        return self.channel

    async def fetch_channel(self, _id):
        if self.channel is None:
            raise discord.NotFound(_FakeResponse(404), "unknown channel")
        return self.channel

    def add_view(self, view):
        self.views.append(view)


def make_cog(channel=None):
    cog = WebPanelsCog.__new__(WebPanelsCog)
    cog.bot = FakeBot(channel)
    cog._task = None
    cog.processed = cog.failed = cog.restored = 0
    return cog


def test_publish_sends_a_new_message_and_registers_the_view():
    channel = FakeChannel()
    cog = make_cog(channel)
    row = {
        "id": 1,
        "action": "publish",
        "channel_id": 123,
        "message_id": None,
        "payload": minimal_payload(components=[role_button_row()]),
    }
    result_id, error = asyncio.run(cog.handle_row(row))
    assert error is None
    assert result_id == 555000
    assert isinstance(channel.sent[0]["embed"], discord.Embed)
    assert len(cog.bot.views) == 1
    assert cog.bot.views[0].is_persistent() is True


def test_publish_without_components_does_not_register_a_view():
    channel = FakeChannel()
    cog = make_cog(channel)
    row = {"id": 1, "action": "publish", "channel_id": 1, "payload": minimal_payload()}
    _, error = asyncio.run(cog.handle_row(row))
    assert error is None
    assert cog.bot.views == []


def test_update_edits_the_live_message_in_place():
    channel = FakeChannel()
    channel.messages[999] = FakeMessage(999)
    cog = make_cog(channel)
    row = {
        "id": 2,
        "action": "update",
        "channel_id": 1,
        "message_id": 999,
        "payload": minimal_payload(embed={"title": "Nový", "description": "d"}),
    }
    result_id, error = asyncio.run(cog.handle_row(row))
    assert (result_id, error) == (999, None)
    assert channel.messages[999].edited["embed"].title == "Nový"
    assert channel.sent == []  # nothing new was posted


def test_update_without_a_message_id_fails_readably():
    cog = make_cog(FakeChannel())
    row = {"id": 3, "action": "update", "channel_id": 1, "payload": minimal_payload()}
    result_id, error = asyncio.run(cog.handle_row(row))
    assert result_id is None
    assert "message_id" in error


def test_update_of_a_deleted_message_fails_without_raising():
    cog = make_cog(FakeChannel())
    row = {
        "id": 4,
        "action": "update",
        "channel_id": 1,
        "message_id": 4242,
        "payload": minimal_payload(),
    }
    result_id, error = asyncio.run(cog.handle_row(row))
    assert result_id is None
    assert "neexistuje" in error


def test_unpublish_deletes_the_message():
    channel = FakeChannel()
    channel.messages[777] = FakeMessage(777)
    cog = make_cog(channel)
    row = {"id": 5, "action": "unpublish", "channel_id": 1, "message_id": 777, "payload": {}}
    result_id, error = asyncio.run(cog.handle_row(row))
    assert (result_id, error) == (777, None)
    assert channel.messages[777].deleted is True


def test_unpublish_of_an_already_deleted_message_is_a_success():
    """The desired end state is 'not there' — it already is."""
    cog = make_cog(FakeChannel())
    row = {"id": 6, "action": "unpublish", "channel_id": 1, "message_id": 1, "payload": {}}
    assert asyncio.run(cog.handle_row(row)) == (1, None)


def test_unpublish_without_a_message_id_fails():
    cog = make_cog(FakeChannel())
    row = {"id": 7, "action": "unpublish", "channel_id": 1, "message_id": None, "payload": {}}
    result_id, error = asyncio.run(cog.handle_row(row))
    assert result_id is None
    assert "message_id" in error


def test_an_invalid_payload_fails_the_row_and_never_touches_discord():
    channel = FakeChannel()
    cog = make_cog(channel)
    row = {
        "id": 8,
        "action": "publish",
        "channel_id": 1,
        "payload": {"panel_id": "p", "embed": {"title": "x" * 300, "description": "d"}},
    }
    result_id, error = asyncio.run(cog.handle_row(row))
    assert result_id is None
    assert "embed.title" in error
    assert channel.sent == []


def test_a_missing_channel_fails_the_row():
    cog = make_cog(None)
    row = {"id": 9, "action": "publish", "channel_id": 1, "payload": minimal_payload()}
    result_id, error = asyncio.run(cog.handle_row(row))
    assert result_id is None
    assert "neexistuje" in error


def test_a_bogus_channel_id_fails_the_row():
    cog = make_cog(FakeChannel())
    row = {"id": 10, "action": "publish", "channel_id": "abc", "payload": minimal_payload()}
    result_id, error = asyncio.run(cog.handle_row(row))
    assert result_id is None
    assert "channel_id" in error


def test_process_once_marks_done_and_failed_and_never_raises(monkeypatch):
    channel = FakeChannel()
    cog = make_cog(channel)
    closed = []

    rows = [
        {"id": 1, "action": "publish", "channel_id": 1, "payload": minimal_payload()},
        {"id": 2, "action": "publish", "channel_id": 1, "payload": {"panel_id": "p"}},
    ]

    async def fake_pending(pool, *, limit=10):
        return rows

    async def fake_done(pool, row_id, *, result_message_id):
        closed.append(("done", row_id, result_message_id))

    async def fake_failed(pool, row_id, error):
        closed.append(("failed", row_id, error))

    monkeypatch.setattr(
        "bot.cogs.web_panels_cog.database_service", type("S", (), {"pool": object()})()
    )
    monkeypatch.setattr(PanelPublishQueries, "fetch_pending", fake_pending)
    monkeypatch.setattr(PanelPublishQueries, "mark_done", fake_done)
    monkeypatch.setattr(PanelPublishQueries, "mark_failed", fake_failed)

    handled = asyncio.run(cog.process_once())
    assert handled == 2
    assert closed[0][:2] == ("done", 1)
    assert closed[1][0] == "failed" and closed[1][1] == 2
    assert cog.processed == 1 and cog.failed == 1


def test_process_once_is_a_no_op_without_a_pool(monkeypatch):
    cog = make_cog(FakeChannel())
    monkeypatch.setattr("bot.cogs.web_panels_cog.database_service", type("S", (), {"pool": None})())
    assert asyncio.run(cog.process_once()) == 0


def test_restore_views_rebuilds_persistent_views_from_the_db(monkeypatch):
    cog = make_cog(FakeChannel())

    async def fake_live(pool, *, limit=200):
        return [
            {
                "result_message_id": 1,
                "payload": minimal_payload(components=[role_button_row(key="a")]),
            },
            {"result_message_id": 2, "payload": minimal_payload()},  # nothing interactive
            {"result_message_id": 3, "payload": {"broken": True}},  # invalid -> skipped
        ]

    monkeypatch.setattr(
        "bot.cogs.web_panels_cog.database_service", type("S", (), {"pool": object()})()
    )
    monkeypatch.setattr(PanelPublishQueries, "load_live_panels", fake_live)

    assert asyncio.run(cog.restore_views()) == 1
    assert {i.custom_id for i in cog.bot.views[0].children} == {"vsb:web:test-panel:a"}


# --------------------------------------------------------------------------- #
# `{role}` v panelu (§6) — komponenta zná roli, kterou uděluje
# --------------------------------------------------------------------------- #
class FakeRole:
    def __init__(self, role_id, name):
        self.id = role_id
        self.name = name


class FakeGuild:
    def __init__(self, name="VŠB-TUO Discord", member_count=2480, roles=()):
        self.name = name
        self.member_count = member_count
        self._roles = {r.id: r for r in roles}

    def get_role(self, role_id):
        return self._roles.get(role_id)


class GuildChannel(FakeChannel):
    def __init__(self, guild):
        super().__init__()
        self.guild = guild


def test_publish_substitutes_the_button_role_into_its_label():
    role_id = 895558055767457822
    guild = FakeGuild(roles=[FakeRole(role_id, "18+")])
    channel = GuildChannel(guild)
    cog = make_cog(channel)
    row = {
        "id": 1,
        "action": "publish",
        "channel_id": 1,
        "payload": minimal_payload(
            embed={"title": "{server}", "description": "Role: {role}"},
            components=[
                {
                    "type": "buttons",
                    "buttons": [
                        {
                            "key": "unlock",
                            "label": "Chci {role}",
                            "action": "toggle_role",
                            "role_id": role_id,
                        }
                    ],
                }
            ],
        ),
    }
    _, error = asyncio.run(cog.handle_row(row))
    assert error is None
    view = cog.bot.views[0]
    assert [c.label for c in view.children] == ["Chci 18+"]
    embed = channel.sent[0]["embed"]
    assert embed.title == "VŠB-TUO Discord"
    # Společný text panelu roli nemá — panel jich uděluje víc než jednu.
    assert embed.description == "Role: {role}"


def test_role_names_skips_a_role_the_guild_no_longer_has():
    guild = FakeGuild(roles=[FakeRole(1, "FEI")])
    cog = make_cog()
    spec = {"rows": [{"type": "buttons", "buttons": [{"role_id": 1}, {"role_id": 2}]}]}
    assert cog._role_names(guild, spec) == {1: "FEI"}
    assert cog._role_names(None, spec) == {}
