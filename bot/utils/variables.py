# bot/utils/variables.py
#
# Variable substitution in texts that the web writes and the bot sends to Discord
# (contract docs/2026-07-28-db-kontrakt-web.md §6).
#
# WHY THIS IS A SEPARATE, DISCORD-FREE MODULE
# -------------------------------------------
# The web editor offers `{user}`, `{server}`, `{počet_členů}` and `{role}` and its
# preview fills them with sample values. Until now the bot did NOT substitute them:
# the literal text "{user}" went out to Discord. This module closes that gap and
# does it in one place, so the welcome message, scheduled message, keyword reply
# and published panel all behave the same.
#
# THREE RULES THAT MUST NOT GET LOST
# ----------------------------------
#   1. AN UNKNOWN VARIABLE STAYS LITERAL. `{tohle_neznám}` passes through unchanged
#      and without an exception. Crashing over a typo in a text that is supposed to
#      welcome a new member in five seconds is worse than sending a message with a
#      visible glitch: people see the glitch on Discord and fix it, but nobody sees
#      an exception in the log.
#   2. `{{` and `}}` are literal `{` and `}`. Without that you could not write a
#      JSON example or explain in a welcome message how variables are written.
#   3. Substitution must never overflow a Discord limit. Text is validated BEFORE
#      substitution (otherwise the limit would be counted from "{server}" instead
#      of the server name), so it is truncated after substitution; see
#      :func:`render_spec`.
#
# The module is pure: no discord.py, no database. The only non-text input is the
# roles in :func:`highest_role_name`, and even those are only duck-typed
# (`.position`, `.name`, `.is_default()`), so the function is tested with a stub
# and the module imports nothing else.
from __future__ import annotations

import re
import unicodedata
from typing import Any

from .panel_payload import (
    MAX_AUTHOR_NAME,
    MAX_BUTTON_LABEL,
    MAX_CONTENT,
    MAX_DESCRIPTION,
    MAX_FIELD_NAME,
    MAX_FIELD_VALUE,
    MAX_FOOTER,
    MAX_PLACEHOLDER,
    MAX_SELECT_DESCRIPTION,
    MAX_SELECT_LABEL,
    MAX_TITLE,
)

# --------------------------------------------------------------------------- #
# Variable dictionary
# --------------------------------------------------------------------------- #

#: (canonical token, what it is for, sample value for the web preview).
#: The web has the same list in `src/app/administrace/panely/_payload.ts`; when
#: this one changes, that one must change too, which is why it is in the contract.
VARIABLES: tuple[tuple[str, str, str], ...] = (
    ("user", "zmínka na člověka, kterého se zpráva týká", "@student.novak"),
    ("server", "název serveru", "VŠB-TUO Discord"),
    ("počet_členů", "kolik lidí je na serveru", "2 480"),
    ("role", "role, o kterou v daném místě jde", "Ověřený student"),
)

#: Names only, for quick checks in validation and tests.
VARIABLE_NAMES: tuple[str, ...] = tuple(name for name, _, _ in VARIABLES)

#: Sample values, used by the preview and by `/zpravy test` in the bot.
SAMPLE_VALUES: dict[str, str] = {name: sample for name, _, sample in VARIABLES}

# A single pass over the text: `{{`, `}}`, or `{name}`. The name must not contain
# braces or a line break and is capped at 64 characters; otherwise a whole JSON
# block pasted into an embed description could be treated as a variable.
_TOKEN_RE = re.compile(r"\{\{|\}\}|\{([^{}\r\n]{0,64})\}")


def normalize_name(name: str) -> str:
    """
    The key under which a variable is looked up.

    Normalizes three things that would otherwise break substitution: letter case
    (`{Server}`), spaces inside the braces (`{ server }`) and diacritics
    (`{pocet_clenu}` vs `{počet_členů}`). Diacritics are stripped via NFKD
    decomposition, so both "počet_členů" and "POCET_CLENU" end up as `pocet_clenu`.

    It is applied to BOTH sides (the token in the text and the key in the context),
    so it does not matter how the web wrote the variable or how the bot named it.
    """
    text = unicodedata.normalize("NFKD", str(name or "").strip().casefold())
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def build_context(
    *,
    user: Any = None,
    server: Any = None,
    member_count: Any = None,
    role: Any = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, str]:
    """
    Build the substitution context; `None` values are OMITTED.

    The omission is not a detail: a variable without a value stays literal in
    the text, so `{user}` in a panel (which has no recipient) remains visible as
    `{user}` and it is immediately clear it does not belong there. Substituting
    an empty value instead would silently break the sentence and nobody would
    know why.
    """
    out: dict[str, str] = {}
    if user is not None:
        out["user"] = str(user)
    if server is not None:
        out["server"] = str(server)
    if member_count is not None:
        # Thousands are separated by a non-breaking space (U+00A0), as is usual
        # in Czech; "2 480" does not wrap mid-number on Discord.
        try:
            out["počet_členů"] = f"{int(member_count):,}".replace(",", "\u00a0")
        except (TypeError, ValueError):
            out["počet_členů"] = str(member_count)
    if role is not None:
        out["role"] = str(role)
    for key, value in (extra or {}).items():
        if value is not None:
            out[str(key)] = str(value)
    return out


# --------------------------------------------------------------------------- #
# `{role}`: where the value comes from
# --------------------------------------------------------------------------- #
#
# `{role}` means "the role relevant in this place" and has EXACTLY TWO sources:
#
#   1. for a panel component, the role that the button / option grants
#      (:func:`render_spec` with ``role_names``); there it is unambiguous;
#   2. for a message addressed to a specific person, their highest real role
#      (:func:`highest_role_name`): "Ověřený student", not "@everyone".
#
# Where neither applies (shared panel text, scheduled message), nobody supplies
# a value and the token STAYS LITERAL. That is intentional: an empty string would
# turn "Vítej mezi {role}" into "Vítej mezi " and nobody would know why.


def highest_role_name(roles: Any) -> str | None:
    """
    Name of the highest real role: the value of `{role}` for a person.

    ``roles`` is any iterable of objects with `.position`, `.name` and
    `.is_default()` (a discord.py Role, or a test stub). `@everyone` is skipped:
    everyone has it, so the variable would carry no information. When the person
    has no other role, None is returned -> the token stays literal.

    The NAME is returned, not `<@&id>`: the same value is also substituted into
    button labels, where Discord does not render mentions, and two forms of the
    same variable would be worse than consistent text.
    """
    best = None
    best_position = None
    for role in roles or ():
        try:
            if role.is_default():
                continue
            position = int(role.position)
            name = str(role.name)
        except Exception:  # pragma: no cover - foreign object in the list
            continue
        if not name:
            continue
        if best_position is None or position > best_position:
            best_position, best = position, name
    return best


def spec_role_ids(spec: dict[str, Any] | None) -> list[int]:
    """
    Role IDs referenced by the spec's components (in order, without duplicates).

    The cog uses them to fetch the names from the guild and passes them back to
    :func:`render_spec`. The split is deliberate: this module must not query
    Discord and the cog must not walk the payload shape.
    """
    out: list[int] = []
    seen: set[int] = set()
    if not isinstance(spec, dict):
        return out

    def _take(value: Any) -> None:
        try:
            rid = int(value)
        except (TypeError, ValueError):
            return
        if rid > 0 and rid not in seen:
            seen.add(rid)
            out.append(rid)

    for row in spec.get("rows") or []:
        if not isinstance(row, dict):
            continue
        for button in row.get("buttons") or []:
            if isinstance(button, dict):
                _take(button.get("role_id"))
        for option in row.get("options") or []:
            if isinstance(option, dict):
                _take(option.get("role_id"))
    return out


def _with_role(values: dict[str, Any] | None, role_name: Any) -> dict[str, Any] | None:
    """``values`` + `{role}` of that specific component (without mutating the input)."""
    if not role_name:
        return values
    return {**(values or {}), "role": str(role_name)}


# --------------------------------------------------------------------------- #
# Substitution into text
# --------------------------------------------------------------------------- #


def render(text: Any, values: dict[str, Any] | None, *, limit: int | None = None) -> str:
    """
    Substitute variables into a single text.

    Never raises and never returns `None`: anything that is not text comes back
    as an empty string, because the caller puts the result straight into an
    embed.

    ``limit`` truncates the RESULT. The source text was validated before
    substitution, so the post-substitution length is the only place where the
    limit can still be enforced.
    """
    if not isinstance(text, str) or not text:
        return ""
    table = {normalize_name(k): str(v) for k, v in (values or {}).items()}

    def swap(m: re.Match[str]) -> str:
        whole = m.group(0)
        if whole == "{{":
            return "{"
        if whole == "}}":
            return "}"
        name = normalize_name(m.group(1))
        # Unknown variable -> original text unchanged (rule 1).
        return table.get(name, whole)

    out = _TOKEN_RE.sub(swap, text)
    if limit is not None and len(out) > limit:
        out = out[:limit]
    return out


def has_variables(text: Any) -> bool:
    """Does the text contain at least one variable (even unknown)? Escaped `{{` does not count."""
    if not isinstance(text, str) or not text:
        return False
    return any(m.group(1) is not None for m in _TOKEN_RE.finditer(text))


def unknown_names(text: Any, values: dict[str, Any] | None = None) -> list[str]:
    """
    Variables present in the text that the context (or the dictionary) does not know.

    Used for warnings on the web and in the bot log, not for rejecting the
    message. Returns them in order of first occurrence, without duplicates, as
    originally written.
    """
    if not isinstance(text, str) or not text:
        return []
    known = {normalize_name(k) for k in (values or SAMPLE_VALUES)}
    out: list[str] = []
    seen: set[str] = set()
    for m in _TOKEN_RE.finditer(text):
        raw = m.group(1)
        if raw is None:
            continue
        key = normalize_name(raw)
        if key in known or key in seen:
            continue
        seen.add(key)
        out.append(raw)
    return out


# --------------------------------------------------------------------------- #
# Substitution into a whole message
# --------------------------------------------------------------------------- #


def render_embed(
    embed: dict[str, Any] | None, values: dict[str, Any] | None
) -> dict[str, Any] | None:
    """
    Substitute variables into all TEXTS of an embed (not into URLs).

    URLs are deliberately left alone: `{user}` inside a URL would, after
    substitution to "@someone", stop being a valid URL and Discord would reject
    the whole embed with a 400 that nobody reads. If you want a variable in a
    link, put it in the text.
    """
    if not isinstance(embed, dict):
        return None
    out = dict(embed)

    if "title" in out:
        out["title"] = render(out["title"], values, limit=MAX_TITLE)
    if "description" in out:
        out["description"] = render(out["description"], values, limit=MAX_DESCRIPTION)

    author = out.get("author")
    if isinstance(author, dict) and "name" in author:
        out["author"] = {**author, "name": render(author["name"], values, limit=MAX_AUTHOR_NAME)}

    footer = out.get("footer")
    if isinstance(footer, dict) and "text" in footer:
        out["footer"] = {**footer, "text": render(footer["text"], values, limit=MAX_FOOTER)}

    fields = out.get("fields")
    if isinstance(fields, list):
        out["fields"] = [
            (
                {
                    **f,
                    "name": render(f.get("name"), values, limit=MAX_FIELD_NAME),
                    "value": render(f.get("value"), values, limit=MAX_FIELD_VALUE),
                }
                if isinstance(f, dict)
                else f
            )
            for f in fields
        ]
    return out


def render_spec(
    spec: dict[str, Any],
    values: dict[str, Any] | None,
    *,
    role_names: dict[int, str] | None = None,
) -> dict[str, Any]:
    """
    Substitute variables into a validated spec (output of ``panel_payload.validate_payload``).

    The order is fixed and cannot be swapped: validation FIRST, substitution
    AFTER. If substitution ran earlier, the title limit would be counted from
    "{server}" (eight characters) instead of the server name, and the text would
    pass validation only to be rejected by Discord. That is why everything here
    is truncated to the contract limits right away.

    ``role_names`` (role id -> name) substitutes `{role}` **per component**: a
    button that grants "Ověřený student" gets exactly that role in its label. In
    the shared panel text (content, embed), on the other hand, `{role}` has no
    value and stays literal: the panel grants several roles and picking one of
    them would be a lie.

    Returns a NEW spec; the input is not modified, so the same spec can be reused
    with a different context (e.g. for another member).
    """
    if not isinstance(spec, dict):
        return {}
    if not values and not role_names:
        # Without a context there is nothing to substitute; return the input
        # unchanged and do not waste time walking the rows.
        return spec
    role_names = role_names or {}

    out = dict(spec)
    out["content"] = render(spec.get("content"), values, limit=MAX_CONTENT) or None
    out["embed"] = render_embed(spec.get("embed"), values)

    rows: list[dict[str, Any]] = []
    for row in spec.get("rows") or []:
        if not isinstance(row, dict):
            continue
        if row.get("type") == "select":
            new_row = dict(row)
            if row.get("placeholder"):
                new_row["placeholder"] = render(row["placeholder"], values, limit=MAX_PLACEHOLDER)
            options: list[Any] = []
            for o in row.get("options") or []:
                if not isinstance(o, dict):
                    options.append(o)
                    continue
                local = _with_role(values, role_names.get(o.get("role_id")))
                options.append(
                    {
                        **o,
                        "label": render(o.get("label"), local, limit=MAX_SELECT_LABEL),
                        "description": (
                            render(o["description"], local, limit=MAX_SELECT_DESCRIPTION)
                            if o.get("description")
                            else o.get("description")
                        ),
                    }
                )
            new_row["options"] = options
            rows.append(new_row)
            continue

        new_row = dict(row)
        buttons: list[Any] = []
        for b in row.get("buttons") or []:
            if not isinstance(b, dict):
                buttons.append(b)
                continue
            local = _with_role(values, role_names.get(b.get("role_id")))
            buttons.append({**b, "label": render(b.get("label"), local, limit=MAX_BUTTON_LABEL)})
        new_row["buttons"] = buttons
        rows.append(new_row)
    out["rows"] = rows
    return out
