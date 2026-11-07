# bot/utils/panel_payload.py
#
# Validation + normalization of the panel payloads the web writes into
# ``panel_publish_queue`` (contract docs/2026-07-28-db-kontrakt-web.md §5).
#
# WHY IT IS A SEPARATE, DISCORD-FREE MODULE
# -----------------------------------------
# The web's MEE6-style editor can produce anything: a 9000-character embed, six
# component rows, a select with 40 options, a ``javascript:`` link. Discord
# answers those with a 400 and a JSON blob nobody can read. So every structural
# limit is checked HERE, before a single API call, and a rejected payload
# becomes ``status='failed'`` with a Czech sentence the editor can show next to
# the offending field — never an exception and never a crashed loop.
#
# The output ("spec") is already shaped the way discord.py wants it: the embed
# part is a dict for ``discord.Embed.from_dict`` and the component part is a
# flat list of rows the cog turns into a persistent View.
from __future__ import annotations

import re
from typing import Any

# custom_id layout: vsb:web:<panel_id>:<key>   (Discord limit: 100 chars)
WEB_PREFIX = "vsb:web"
MAX_CUSTOM_ID = 100

# Discord structural limits (2026-07). Kept as named constants because the web
# needs the exact same numbers in its editor.
MAX_TITLE = 256
MAX_DESCRIPTION = 4096
MAX_FIELDS = 25
MAX_FIELD_NAME = 256
MAX_FIELD_VALUE = 1024
MAX_FOOTER = 2048
MAX_AUTHOR_NAME = 256
MAX_EMBED_TOTAL = 6000
MAX_CONTENT = 2000
MAX_ROWS = 5
MAX_BUTTONS_PER_ROW = 5
MAX_BUTTON_LABEL = 80
MAX_SELECT_OPTIONS = 25
MAX_SELECT_LABEL = 100
MAX_SELECT_DESCRIPTION = 100
MAX_PLACEHOLDER = 150

BUTTON_STYLES = ("primary", "secondary", "success", "danger")
BUTTON_ACTIONS = ("toggle_role",)
SELECT_ACTIONS = ("set_roles",)

_RE_PANEL_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_RE_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_RE_HEX_COLOR = re.compile(r"^#?([0-9a-fA-F]{6})$")
# Discord's own URL validator (URL_TYPE_INVALID_URL, verified against the API
# 2026-07-29): scheme http/https in any letter case, but the host MUST be a
# dotted domain made of [a-z0-9-] labels — both ``http://asdsad`` and
# ``http://as_d.cz`` return 400. Diacritics pass in the path, not in the domain.
_RE_HOSTNAME = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# custom_id
# --------------------------------------------------------------------------- #


def build_component_id(panel_id: str, key: str) -> str:
    """``vsb:web:<panel_id>:<key>`` — carries NO message id, so the view stays
    valid after the message is edited, reposted or the bot restarted."""
    return f"{WEB_PREFIX}:{panel_id}:{key}"


def parse_component_id(custom_id: str | None) -> tuple[str, str] | None:
    """Inverse of :func:`build_component_id`; None when it is not ours.

    Deliberately strict about the segment count so it can never collide with
    the hand-written panels' ``vsb:<panel>:<row>`` ids (three segments).
    """
    parts = str(custom_id or "").split(":")
    if len(parts) != 4 or parts[0] != "vsb" or parts[1] != "web":
        return None
    if not parts[2] or not parts[3]:
        return None
    return parts[2], parts[3]


# --------------------------------------------------------------------------- #
# Small coercions
# --------------------------------------------------------------------------- #


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _is_http_url(value: Any) -> bool:
    """Only what Discord accepts too — an ``http(s)://`` prefix is not enough.

    A prefix check let ``HTTP://ASDSAD`` through to the API and publishing ended
    with an English 400 in the queue instead of a Czech sentence next to the
    field. So this checks the same as Discord: no whitespace and a host in
    domain form (see _RE_HOSTNAME).
    """
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value.lower().startswith(("http://", "https://")):
        return False
    if any(ch.isspace() for ch in value):
        return False
    host = value.split("://", 1)[1]
    for sep in ("/", "?", "#"):
        host = host.split(sep, 1)[0]
    host = host.rsplit("@", 1)[-1]  # user:pass@ before the host
    if ":" in host:
        host, _, port = host.partition(":")
        if not port.isdigit():
            return False
    return bool(_RE_HOSTNAME.match(host))


def _snowflake(value: Any) -> int | None:
    """Discord ids arrive as int or as a string (JSON precision). 0 is invalid."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isdigit():
        out = int(value)
        return out if out > 0 else None
    return None


def parse_color(value: Any) -> int | None:
    """Accept ``0xRRGGBB`` int or ``"#rrggbb"`` string. None = Discord default."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 0xFFFFFF else None
    if isinstance(value, str):
        m = _RE_HEX_COLOR.match(value.strip())
        if m:
            return int(m.group(1), 16)
    return None


# --------------------------------------------------------------------------- #
# Embed
# --------------------------------------------------------------------------- #


def _validate_embed(raw: Any, errors: list[str]) -> dict[str, Any] | None:
    """Build a ``discord.Embed.from_dict``-shaped dict, appending problems."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        errors.append("embed: musí být objekt")
        return None

    out: dict[str, Any] = {}
    total = 0

    title = _text(raw.get("title")).strip()
    if title:
        if len(title) > MAX_TITLE:
            errors.append(f"embed.title: {len(title)} znaků (max {MAX_TITLE})")
        out["title"] = title
        total += len(title)

    description = _text(raw.get("description"))
    if description:
        if len(description) > MAX_DESCRIPTION:
            errors.append(f"embed.description: {len(description)} znaků (max {MAX_DESCRIPTION})")
        out["description"] = description
        total += len(description)

    if raw.get("url") is not None:
        if not _is_http_url(raw.get("url")):
            errors.append(
                "embed.url: musí být úplná http(s) adresa s doménou (např. https://vsb.cz)"
            )
        else:
            out["url"] = raw["url"]

    color = parse_color(raw.get("color"))
    if color is not None:
        out["color"] = color
    elif raw.get("color") not in (None, ""):
        errors.append("embed.color: očekávám číslo 0-16777215 nebo '#rrggbb'")

    timestamp = raw.get("timestamp")
    if isinstance(timestamp, str) and timestamp.strip():
        out["timestamp"] = timestamp.strip()

    author = raw.get("author")
    if isinstance(author, dict):
        name = _text(author.get("name")).strip()
        if name:
            if len(name) > MAX_AUTHOR_NAME:
                errors.append(f"embed.author.name: {len(name)} znaků (max {MAX_AUTHOR_NAME})")
            node: dict[str, Any] = {"name": name}
            total += len(name)
            for key in ("url", "icon_url"):
                if author.get(key) is not None:
                    if _is_http_url(author.get(key)):
                        node[key] = author[key]
                    else:
                        errors.append(
                            f"embed.author.{key}: musí být úplná http(s) adresa s doménou"
                        )
            out["author"] = node
    elif author is not None:
        errors.append("embed.author: musí být objekt")

    footer = raw.get("footer")
    if isinstance(footer, dict):
        text = _text(footer.get("text"))
        if text:
            if len(text) > MAX_FOOTER:
                errors.append(f"embed.footer.text: {len(text)} znaků (max {MAX_FOOTER})")
            node = {"text": text}
            total += len(text)
            if footer.get("icon_url") is not None:
                if _is_http_url(footer.get("icon_url")):
                    node["icon_url"] = footer["icon_url"]
                else:
                    errors.append("embed.footer.icon_url: musí být úplná http(s) adresa s doménou")
            out["footer"] = node
    elif isinstance(footer, str) and footer:
        if len(footer) > MAX_FOOTER:
            errors.append(f"embed.footer: {len(footer)} znaků (max {MAX_FOOTER})")
        out["footer"] = {"text": footer}
        total += len(footer)
    elif footer is not None:
        errors.append("embed.footer: musí být objekt nebo text")

    for key in ("image", "thumbnail"):
        value = raw.get(key)
        if value is None:
            continue
        url = value.get("url") if isinstance(value, dict) else value
        if _is_http_url(url):
            out[key] = {"url": url}
        else:
            errors.append(f"embed.{key}: musí být úplná http(s) adresa s doménou")

    fields = raw.get("fields")
    if fields is not None:
        if not isinstance(fields, list):
            errors.append("embed.fields: musí být pole")
        else:
            if len(fields) > MAX_FIELDS:
                errors.append(f"embed.fields: {len(fields)} polí (max {MAX_FIELDS})")
            built: list[dict[str, Any]] = []
            for i, field in enumerate(fields[:MAX_FIELDS]):
                if not isinstance(field, dict):
                    errors.append(f"embed.fields[{i}]: musí být objekt")
                    continue
                name = _text(field.get("name")).strip()
                value = _text(field.get("value"))
                if not name or not value:
                    errors.append(f"embed.fields[{i}]: 'name' i 'value' jsou povinné")
                    continue
                if len(name) > MAX_FIELD_NAME:
                    errors.append(
                        f"embed.fields[{i}].name: {len(name)} znaků (max {MAX_FIELD_NAME})"
                    )
                if len(value) > MAX_FIELD_VALUE:
                    errors.append(
                        f"embed.fields[{i}].value: {len(value)} znaků (max {MAX_FIELD_VALUE})"
                    )
                total += len(name) + len(value)
                built.append(
                    {"name": name, "value": value, "inline": bool(field.get("inline", False))}
                )
            if built:
                out["fields"] = built

    if total > MAX_EMBED_TOTAL:
        errors.append(f"embed: součet textů {total} znaků (max {MAX_EMBED_TOTAL})")

    if not out:
        errors.append("embed: je prázdný")
        return None
    out["type"] = "rich"
    return out


# --------------------------------------------------------------------------- #
# Components
# --------------------------------------------------------------------------- #


def _validate_button(
    raw: Any, panel_id: str, row_i: int, btn_i: int, keys: set[str], errors: list[str]
) -> dict[str, Any] | None:
    where = f"components[{row_i}].buttons[{btn_i}]"
    if not isinstance(raw, dict):
        errors.append(f"{where}: musí být objekt")
        return None

    label = _text(raw.get("label")).strip()
    emoji = _text(raw.get("emoji")).strip() or None
    if len(label) > MAX_BUTTON_LABEL:
        errors.append(f"{where}.label: {len(label)} znaků (max {MAX_BUTTON_LABEL})")
    if not label and not emoji:
        errors.append(f"{where}: chybí 'label' i 'emoji'")
        return None

    # Link button — no custom_id, no interaction, no persistence problem.
    if raw.get("url") is not None or raw.get("style") == "link":
        if not _is_http_url(raw.get("url")):
            errors.append(f"{where}.url: musí být úplná http(s) adresa s doménou")
            return None
        return {
            "kind": "link",
            "label": label,
            "emoji": emoji,
            "url": raw["url"],
        }

    action = _text(raw.get("action")).strip() or "toggle_role"
    if action not in BUTTON_ACTIONS:
        errors.append(f"{where}.action: {action!r} (povoleno: {', '.join(BUTTON_ACTIONS)})")
        return None

    key = _text(raw.get("key")).strip()
    if not _RE_KEY.match(key):
        errors.append(f"{where}.key: povinný, [a-z0-9_-], max 40 znaků")
        return None
    if key in keys:
        errors.append(f"{where}.key: duplicitní klíč {key!r}")
        return None
    keys.add(key)

    role_id = _snowflake(raw.get("role_id"))
    if role_id is None:
        errors.append(f"{where}.role_id: chybí nebo není platné Discord ID")
        return None

    style = _text(raw.get("style")).strip().lower() or "secondary"
    if style not in BUTTON_STYLES:
        errors.append(f"{where}.style: {style!r} (povoleno: {', '.join(BUTTON_STYLES)})")
        style = "secondary"

    custom_id = build_component_id(panel_id, key)
    if len(custom_id) > MAX_CUSTOM_ID:
        errors.append(f"{where}: custom_id {len(custom_id)} znaků (max {MAX_CUSTOM_ID})")
        return None

    return {
        "kind": "button",
        "key": key,
        "action": action,
        "label": label,
        "emoji": emoji,
        "style": style,
        "role_id": role_id,
        "custom_id": custom_id,
    }


def _validate_select(
    raw: dict[str, Any], panel_id: str, row_i: int, keys: set[str], errors: list[str]
) -> dict[str, Any] | None:
    where = f"components[{row_i}]"

    action = _text(raw.get("action")).strip() or "set_roles"
    if action not in SELECT_ACTIONS:
        errors.append(f"{where}.action: {action!r} (povoleno: {', '.join(SELECT_ACTIONS)})")
        return None

    key = _text(raw.get("key")).strip()
    if not _RE_KEY.match(key):
        errors.append(f"{where}.key: povinný, [a-z0-9_-], max 40 znaků")
        return None
    if key in keys:
        errors.append(f"{where}.key: duplicitní klíč {key!r}")
        return None
    keys.add(key)

    raw_options = raw.get("options")
    if not isinstance(raw_options, list) or not raw_options:
        errors.append(f"{where}.options: alespoň jedna volba je povinná")
        return None
    if len(raw_options) > MAX_SELECT_OPTIONS:
        errors.append(f"{where}.options: {len(raw_options)} voleb (max {MAX_SELECT_OPTIONS})")

    options: list[dict[str, Any]] = []
    seen_roles: set[int] = set()
    for i, opt in enumerate(raw_options[:MAX_SELECT_OPTIONS]):
        if not isinstance(opt, dict):
            errors.append(f"{where}.options[{i}]: musí být objekt")
            continue
        label = _text(opt.get("label")).strip()
        if not label:
            errors.append(f"{where}.options[{i}].label: je povinný")
            continue
        if len(label) > MAX_SELECT_LABEL:
            errors.append(
                f"{where}.options[{i}].label: {len(label)} znaků (max {MAX_SELECT_LABEL})"
            )
        role_id = _snowflake(opt.get("role_id"))
        if role_id is None:
            errors.append(f"{where}.options[{i}].role_id: chybí nebo není platné Discord ID")
            continue
        if role_id in seen_roles:
            errors.append(f"{where}.options[{i}].role_id: role {role_id} je v nabídce dvakrát")
            continue
        seen_roles.add(role_id)
        description = _text(opt.get("description")).strip() or None
        if description and len(description) > MAX_SELECT_DESCRIPTION:
            errors.append(
                f"{where}.options[{i}].description: {len(description)} znaků "
                f"(max {MAX_SELECT_DESCRIPTION})"
            )
        options.append(
            {
                "label": label[:MAX_SELECT_LABEL],
                "role_id": role_id,
                "emoji": _text(opt.get("emoji")).strip() or None,
                "description": description,
                "default": bool(opt.get("default", False)),
            }
        )

    if not options:
        errors.append(f"{where}.options: žádná použitelná volba")
        return None

    min_values = raw.get("min_values", 0)
    max_values = raw.get("max_values", 1)
    try:
        min_values = int(min_values)
        max_values = int(max_values)
    except (TypeError, ValueError):
        errors.append(f"{where}: min_values/max_values musí být čísla")
        return None
    if min_values < 0 or min_values > len(options):
        errors.append(f"{where}.min_values: {min_values} (povoleno 0-{len(options)})")
        return None
    if max_values < 1 or max_values > len(options):
        errors.append(f"{where}.max_values: {max_values} (povoleno 1-{len(options)})")
        return None
    if min_values > max_values:
        errors.append(f"{where}: min_values ({min_values}) > max_values ({max_values})")
        return None

    placeholder = _text(raw.get("placeholder")).strip() or None
    if placeholder and len(placeholder) > MAX_PLACEHOLDER:
        errors.append(f"{where}.placeholder: {len(placeholder)} znaků (max {MAX_PLACEHOLDER})")
        placeholder = placeholder[:MAX_PLACEHOLDER]

    custom_id = build_component_id(panel_id, key)
    if len(custom_id) > MAX_CUSTOM_ID:
        errors.append(f"{where}: custom_id {len(custom_id)} znaků (max {MAX_CUSTOM_ID})")
        return None

    return {
        "type": "select",
        "key": key,
        "action": action,
        "placeholder": placeholder,
        "min_values": min_values,
        "max_values": max_values,
        "options": options,
        "custom_id": custom_id,
    }


def _validate_components(raw: Any, panel_id: str, errors: list[str]) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append("components: musí být pole řádků")
        return []
    if len(raw) > MAX_ROWS:
        errors.append(f"components: {len(raw)} řádků (max {MAX_ROWS})")

    rows: list[dict[str, Any]] = []
    keys: set[str] = set()
    for row_i, row in enumerate(raw[:MAX_ROWS]):
        if not isinstance(row, dict):
            errors.append(f"components[{row_i}]: musí být objekt")
            continue
        row_type = _text(row.get("type")).strip().lower()
        if not row_type:
            row_type = "select" if "options" in row else "buttons"

        if row_type in ("buttons", "button"):
            raw_buttons = row.get("buttons")
            if not isinstance(raw_buttons, list) or not raw_buttons:
                errors.append(f"components[{row_i}].buttons: alespoň jedno tlačítko")
                continue
            if len(raw_buttons) > MAX_BUTTONS_PER_ROW:
                errors.append(
                    f"components[{row_i}]: {len(raw_buttons)} tlačítek v řádku "
                    f"(max {MAX_BUTTONS_PER_ROW})"
                )
            buttons = []
            for btn_i, btn in enumerate(raw_buttons[:MAX_BUTTONS_PER_ROW]):
                built = _validate_button(btn, panel_id, row_i, btn_i, keys, errors)
                if built:
                    buttons.append(built)
            if buttons:
                rows.append({"type": "buttons", "buttons": buttons})
        elif row_type == "select":
            built_select = _validate_select(row, panel_id, row_i, keys, errors)
            if built_select:
                rows.append(built_select)
        else:
            errors.append(f"components[{row_i}].type: {row_type!r} (povoleno: buttons, select)")
    return rows


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def validate_payload(payload: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """
    Validate a web payload and normalize it into a publish spec.

    Returns ``(spec, errors)``. ``spec`` is None whenever ``errors`` is
    non-empty — the queue row then becomes ``failed`` with the joined errors as
    its ``error`` text. Never raises: the whole point is that a malformed
    payload is data, not an exception.
    """
    errors: list[str] = []
    if not isinstance(payload, dict):
        return None, ["payload: musí být JSON objekt"]

    panel_id = _text(payload.get("panel_id")).strip()
    if not _RE_PANEL_ID.match(panel_id):
        errors.append("panel_id: povinný, [a-z0-9_-], max 40 znaků, začíná písmenem/číslicí")
        panel_id = panel_id or "invalid"

    content = _text(payload.get("content"))
    if len(content) > MAX_CONTENT:
        errors.append(f"content: {len(content)} znaků (max {MAX_CONTENT})")

    embed = _validate_embed(payload.get("embed"), errors) if payload.get("embed") else None
    rows = _validate_components(payload.get("components"), panel_id, errors)

    if not content and embed is None:
        errors.append("payload: zpráva musí mít 'embed' nebo 'content'")

    if errors:
        return None, errors
    return {
        "panel_id": panel_id,
        "content": content or None,
        "embed": embed,
        "rows": rows,
    }, []


def describe_errors(errors: list[str], *, limit: int = 10) -> str:
    """Join validation errors into the one-line ``error`` column value."""
    shown = errors[:limit]
    extra = len(errors) - len(shown)
    text = "; ".join(shown)
    if extra > 0:
        text += f"; … a další {extra}"
    return text[:1000]


def find_component(spec: dict[str, Any], key: str) -> dict[str, Any] | None:
    """Look a component up by its key inside a validated spec."""
    for row in spec.get("rows", []):
        if row.get("type") == "select" and row.get("key") == key:
            return row
        for button in row.get("buttons", []):
            if button.get("key") == key:
                return button
    return None
