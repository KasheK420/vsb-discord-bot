# bot/utils/bot_actions.py
#
# Pure logic behind `bot_actions` — the one channel through which the web may
# make the bot DO something (docs/2026-07-28-kontrakt-ovladani.md).
#
# Everything here is side-effect free and unit tested, because this is where the
# contract's promises actually live:
#
#   * payload limits are TRIMMED, never rejected — a web form that sends
#     "999999 minut" gets 28 days, not an error nobody reads;
#   * ``refused`` and ``failed`` are different answers. Refused means the bot
#     considered the request and declined (no permission, higher role, shadow
#     mode); failed means something broke. The UI colours them differently, so
#     misclassifying an outage as a refusal would quietly hide a real problem;
#   * the audit reason always names the web and the requester, so a bystander
#     reading Discord's audit log can tell a browser-issued ban from a slash
#     command without opening the admin panel.
#
# Nothing in this module imports discord or touches the database; the cog does
# that. The split exists so the rules can be tested without a Discord gateway.
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from bot.services.smart_moderation_service import validate_mod_target

# --------------------------------------------------------------------------- #
# Statuses
# --------------------------------------------------------------------------- #
STATUS_PENDING = "pending"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
STATUS_REFUSED = "refused"
VALID_STATUS = (STATUS_PENDING, STATUS_DONE, STATUS_FAILED, STATUS_REFUSED)

# --------------------------------------------------------------------------- #
# Payload limits (contract, rule 4: "limits are clamped, not rejected")
# --------------------------------------------------------------------------- #
MIN_TIMEOUT_MINUTES = 1
MAX_TIMEOUT_MINUTES = 40320  # 28 days, Discord's hard ceiling
DEFAULT_TIMEOUT_MINUTES = 10
MIN_DELETE_DAYS = 0
MAX_DELETE_DAYS = 7
DEFAULT_DELETE_DAYS = 0
MIN_IP_BAN_HOURS = 1
MAX_IP_BAN_HOURS = 8760  # one year
DEFAULT_IP_BAN_HOURS = 24

# Discord's X-Audit-Log-Reason header limit.
AUDIT_REASON_LIMIT = 512
# What we store back in ``error`` — the column is text, but the web renders it
# in a table cell, so keep it readable.
ERROR_LIMIT = 1000


# --------------------------------------------------------------------------- #
# Catalogue of kinds
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class KindSpec:
    """One row of the contract's catalogue."""

    kind: str
    target: str  # "user" | "message" | "none"
    scope: str  # "moderator" | "admin" — enforced by the WEB, mirrored here
    label: str  # Czech, for log lines and refusal messages


KIND_SPECS: dict[str, KindSpec] = {
    s.kind: s
    for s in (
        KindSpec("timeout", "user", "moderator", "umlčení"),
        KindSpec("untimeout", "user", "moderator", "zrušení umlčení"),
        KindSpec("kick", "user", "admin", "vyhození ze serveru"),
        KindSpec("ban", "user", "admin", "ban"),
        KindSpec("unban", "user", "admin", "odbanování"),
        KindSpec("role_add", "user", "admin", "přidání role"),
        KindSpec("role_remove", "user", "admin", "odebrání role"),
        KindSpec("message_delete", "message", "moderator", "smazání zprávy"),
        KindSpec("warning_reset", "user", "moderator", "vynulování varování"),
        KindSpec("honeypot_reset", "user", "moderator", "vynulování pastí"),
        KindSpec("ip_ban", "none", "moderator", "IP ban"),
        KindSpec("ip_unban", "none", "moderator", "zrušení IP banu"),
        KindSpec("reload_config", "none", "admin", "přenačtení konfigurace"),
        KindSpec("resync_panels", "none", "admin", "obnovení panelů"),
    )
}

KINDS: tuple[str, ...] = tuple(KIND_SPECS)
KIND_SET = frozenset(KINDS)
MEMBER_KINDS = frozenset(k for k, s in KIND_SPECS.items() if s.target == "user")
MODERATOR_KINDS = frozenset(k for k, s in KIND_SPECS.items() if s.scope == "moderator")
ADMIN_KINDS = frozenset(k for k, s in KIND_SPECS.items() if s.scope == "admin")

# Shadow mode ("zkušební režim") must never let a punishment through silently.
# The two exemptions below are the only kinds that change nothing outside the
# bot's own process — refusing them would make shadow mode self-defeating,
# because tuning the configuration is exactly what shadow mode is for.
DRY_RUN_EXEMPT_KINDS = frozenset({"reload_config", "resync_panels"})


def kind_label(kind: str) -> str:
    spec = KIND_SPECS.get(kind)
    return spec.label if spec else str(kind)


def requires_target(kind: str) -> bool:
    spec = KIND_SPECS.get(kind)
    return bool(spec and spec.target != "none")


# --------------------------------------------------------------------------- #
# Outcome
# --------------------------------------------------------------------------- #
@dataclass
class ActionOutcome:
    """What the loop writes back into the row."""

    status: str
    error: str | None = None
    result: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == STATUS_DONE


def done(**result: Any) -> ActionOutcome:
    return ActionOutcome(STATUS_DONE, None, dict(result))


def noop(**result: Any) -> ActionOutcome:
    """
    Success that changed nothing — an unban of somebody who is not banned.

    Contract rule 6: repeating an action must never turn into an error, so the
    web can retry safely and a double click cannot produce a red row.
    """
    payload = {"noop": True}
    payload.update(result)
    return ActionOutcome(STATUS_DONE, None, payload)


def refused(message: str, **result: Any) -> ActionOutcome:
    return ActionOutcome(STATUS_REFUSED, str(message)[:ERROR_LIMIT], dict(result))


def failed(message: str, **result: Any) -> ActionOutcome:
    return ActionOutcome(STATUS_FAILED, str(message)[:ERROR_LIMIT], dict(result))


# --------------------------------------------------------------------------- #
# Failure classification
# --------------------------------------------------------------------------- #
# A 4xx from Discord is Discord telling us this request is not allowed or not
# valid — i.e. an answer, which is what `refused` means. 429 and 5xx are an
# outage or throttling: nothing about the request was wrong, so they are
# `failed` and a human decides whether to enqueue a new row.
REFUSING_HTTP_STATUS = frozenset({400, 401, 403, 404, 405, 422})


def classify_http_status(status: Any) -> str:
    """Discord HTTP status -> ``refused`` or ``failed``."""
    try:
        code = int(status)
    except (TypeError, ValueError):
        return STATUS_FAILED
    return STATUS_REFUSED if code in REFUSING_HTTP_STATUS else STATUS_FAILED


# --------------------------------------------------------------------------- #
# Scalar coercion / clamping
# --------------------------------------------------------------------------- #
def clamp_int(value: Any, lo: int, hi: int, *, default: int | None = None) -> int:
    """
    Coerce ``value`` to an int inside ``[lo, hi]``.

    Anything unparseable falls back to ``default`` (or ``lo``), and the result is
    ALWAYS inside the range — the contract says limits are trimmed, not
    rejected, so a bad number must still produce a usable action.
    """
    number: int | None = None
    if isinstance(value, bool):
        number = None  # bool is an int subclass; "True minutes" is not a number
    elif isinstance(value, int):
        number = value
    elif isinstance(value, float):
        number = int(value) if math.isfinite(value) else None
    elif isinstance(value, str):
        text = value.strip()
        if text:
            try:
                number = int(text)
            except ValueError:
                try:
                    number = int(float(text))
                except ValueError:
                    number = None
    if number is None:
        number = lo if default is None else default
    return max(lo, min(hi, number))


def coerce_snowflake(value: Any) -> int | None:
    """
    Discord id from an int or a digit string, else None.

    The web sends ids as strings (JSON cannot hold a 64-bit int safely), so both
    forms must work; anything else is a bug on the caller's side and must not be
    guessed at.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value <= 0 or value != int(value):
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            number = int(text)
            return number if number > 0 else None
    return None


def _as_dict(payload: Any) -> dict[str, Any]:
    return payload if isinstance(payload, dict) else {}


def parse_minutes(payload: Any) -> int:
    """``{minutes:int}`` -> 1..40320 (28 days)."""
    return clamp_int(
        _as_dict(payload).get("minutes"),
        MIN_TIMEOUT_MINUTES,
        MAX_TIMEOUT_MINUTES,
        default=DEFAULT_TIMEOUT_MINUTES,
    )


def parse_delete_days(payload: Any) -> int:
    """``{delete_days:0..7}`` -> 0..7."""
    return clamp_int(
        _as_dict(payload).get("delete_days"),
        MIN_DELETE_DAYS,
        MAX_DELETE_DAYS,
        default=DEFAULT_DELETE_DAYS,
    )


def parse_hours(payload: Any) -> int | None:
    """
    ``{hours:int|null}`` -> 1..8760, or None for a permanent ban.

    A missing key and an explicit null both mean permanent; a present but
    nonsensical value is trimmed to the default rather than silently made
    permanent, because "forever by accident" is the expensive mistake here.
    """
    data = _as_dict(payload)
    if "hours" not in data:
        return None
    value = data["hours"]
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return clamp_int(value, MIN_IP_BAN_HOURS, MAX_IP_BAN_HOURS, default=DEFAULT_IP_BAN_HOURS)


def parse_role_id(payload: Any) -> int | None:
    return coerce_snowflake(_as_dict(payload).get("role_id"))


def parse_channel_id(payload: Any) -> int | None:
    return coerce_snowflake(_as_dict(payload).get("channel_id"))


def parse_ip(payload: Any) -> str | None:
    """``{ip:"…"}`` -> canonical IP/CIDR, or None when it is not one."""
    from bot.services.ip_ban_service import normalize_ip

    value = _as_dict(payload).get("ip")
    if not isinstance(value, str):
        return None
    return normalize_ip(value)


def parse_note(payload: Any, fallback: str) -> str:
    """``{note:"…"}`` with the row's own reason as the fallback."""
    value = _as_dict(payload).get("note")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return fallback


# --------------------------------------------------------------------------- #
# Audit reason
# --------------------------------------------------------------------------- #
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _single_line(text: Any) -> str:
    """Collapse to one line — an audit reason travels in an HTTP header."""
    if text is None:
        return ""
    collapsed = _CONTROL_RE.sub(" ", str(text))
    return re.sub(r"\s+", " ", collapsed).strip()


def audit_reason(reason: Any, requester_name: Any, *, limit: int = AUDIT_REASON_LIMIT) -> str:
    """
    Build ``web: <reason> (<name>)`` for Discord's audit log (contract rule 5).

    The shape is fixed on purpose: anyone scrolling the server's audit log can
    see at a glance that the action came from the browser panel and who asked
    for it, without cross-referencing a database. The reason is truncated before
    the name is, because losing the requester is worse than losing the tail of a
    long explanation.
    """
    text = _single_line(reason) or "bez důvodu"
    who = _single_line(requester_name) or "neznámý"
    prefix = "web: "
    suffix = f" ({who})"
    room = limit - len(prefix) - len(suffix)
    if room < 8:
        # Absurdly long name — trim the name so a reason still fits.
        who = who[: max(1, limit - len(prefix) - 3 - 8)]
        suffix = f" ({who})"
        room = limit - len(prefix) - len(suffix)
    if len(text) > room:
        text = text[: max(0, room - 1)].rstrip() + "…"
    return prefix + text + suffix


# --------------------------------------------------------------------------- #
# Pre-flight checks (no Discord needed)
# --------------------------------------------------------------------------- #
def precheck(
    kind: Any,
    *,
    target_id: Any,
    requested_by: Any,
    bot_id: int | None,
    dry_run: bool = False,
) -> ActionOutcome | None:
    """
    The refusals that can be decided from the row alone.

    Returns a ``refused`` outcome, or None when the request may proceed to the
    Discord-aware part. Order matters: the most specific complaint wins, and
    shadow mode is checked last so a nonsensical row is still reported as
    nonsensical rather than as "we are in shadow mode".
    """
    name = kind if isinstance(kind, str) else ""
    name = name.strip().lower()
    if name not in KIND_SET:
        return refused(
            f"Neznámý druh akce {str(kind)[:60]!r} — bot ho neumí provést.",
            unknown_kind=True,
        )

    if requires_target(name) and not coerce_snowflake(target_id):
        spec = KIND_SPECS[name]
        what = "uživatele" if spec.target == "user" else "zprávy"
        return refused(f"Akce „{spec.label}“ vyžaduje target_id {what}.")

    if name in MEMBER_KINDS:
        target = coerce_snowflake(target_id)
        actor = coerce_snowflake(requested_by)
        # Reuses the very same guard the slash commands use, so a web-issued
        # action can never do something /mod would have blocked.
        problem = validate_mod_target(
            target_id=int(target or 0),
            actor_id=int(actor or 0),
            bot_id=int(bot_id or 0),
            require_role_hierarchy=False,
        )
        if problem:
            return refused(problem)

    if dry_run and name not in DRY_RUN_EXEMPT_KINDS:
        return refused(
            "Bot běží ve zkušebním režimu (dry-run), akce se neprovedla. "
            "Vypni zkušební režim a pošli požadavek znovu.",
            dry_run=True,
        )
    return None


def hierarchy_refusal(*, target_top_role: int | None, bot_top_role: int | None) -> str | None:
    """
    Contract rule 1 — the target must sit strictly below the bot.

    Split out from :func:`precheck` because it needs resolved Discord members,
    which only the cog has.
    """
    if target_top_role is None or bot_top_role is None:
        return None
    if target_top_role >= bot_top_role:
        return "Cíl má na Discordu vyšší nebo stejnou roli než bot — Discord akci nepovolí."
    return None


# --------------------------------------------------------------------------- #
# Logging web actions to the admin log (control contract, §"Processing")
# --------------------------------------------------------------------------- #
#
# Until now a web action ended up only in `bot_actions`, in `shame_events`
# and in the file log. A moderator watching Discord never knew about it:
# a slash command produced an embed, a click in the web did not. The difference
# between "I can see what is happening on the server" and "I have to go ask the
# admin panel" is exactly why people stop looking at the admin channel.
#
# The embed shape is therefore DELIBERATELY the same as `admin.py::_mod_log` (same
# service => same admin channel thread, same fields), with just two additions:
# the source („z webu“) and the request number, so the row can be found in the queue.

#: Service to log under. It must match the slash commands, otherwise web actions
#: would land in a different thread and the unification would exist only on paper.
WEB_LOG_SERVICE = "Manual Moderation"

#: Actions that take something away from someone. Distinguished only for the embed
#: colour: a punishment is orange (must be visible at a glance), a technical action green.
PUNITIVE_KINDS = frozenset({"timeout", "kick", "ban", "message_delete", "ip_ban", "role_remove"})

#: Status -> what shows in the „Stav“ field. A refusal is NOT an error and must not look like one.
STATUS_WORDS: dict[str, str] = {
    STATUS_DONE: "✅ provedeno",
    STATUS_REFUSED: "🚫 odmítnuto botem",
    STATUS_FAILED: "❌ selhalo",
    STATUS_PENDING: "⏳ čeká ve frontě",
}

#: Title prefix. There is only ONE emoji and it is the globe: the logger prepends its
#: own emoji per level (⚠️/❌), so a second cross would just be noise. Severity is
#: carried by colour and level; this prefix carries „z webu“.
_TITLE_PREFIXES: dict[str, str] = {
    STATUS_DONE: "🌐 Zásah z webu",
    STATUS_REFUSED: "🌐 Odmítnuto (z webu)",
    STATUS_FAILED: "🌐 Selhalo (z webu)",
    STATUS_PENDING: "🌐 Čeká (z webu)",
}

#: Limit for a single Discord embed field; text is truncated here so we do not
#: rely on the logger doing it for us.
FIELD_LIMIT = 1000


def web_log_level(status: Any, kind: Any) -> str:
    """
    Log level name (``LogLevel[...]``) for one closed queue row.

    Three-way split per the contract: *failed* is a fault (red), *refused*
    is a valid answer (amber, hence WARNING, not ERROR), *done* is
    success. An executed punishment stays orange even on success: a ban that
    looks like a green receipt in the admin channel gets overlooked.
    """
    name = str(status or "").strip().lower()
    if name == STATUS_FAILED:
        return "ERROR"
    if name == STATUS_REFUSED:
        return "WARNING"
    return "WARNING" if str(kind or "").strip().lower() in PUNITIVE_KINDS else "SUCCESS"


def result_summary(result: Any, *, limit: int = FIELD_LIMIT) -> str:
    """
    ``result`` jsonb -> one readable line for the embed.

    Booleans are translated into Czech and ``noop`` is spelled out: „beze změny“
    is information, whereas ``noop = True`` is something the reader has to translate.
    """
    if not isinstance(result, dict) or not result:
        return "—"
    parts: list[str] = []
    rest = dict(result)
    if rest.pop("noop", False):
        parts.append("beze změny (nebylo co provést)")
    for key, value in rest.items():
        if isinstance(value, bool):
            value = "ano" if value else "ne"
        parts.append(f"`{key}`: {value}")
    text = ", ".join(parts) or "—"
    return text[: max(1, limit)]


def target_label(kind: Any, target_id: Any) -> str | None:
    """
    How the action's target is written in the log, or None when it has no target.

    A message is NOT a user: `<@id>` would turn a deleted message into a mention
    of a random person with the same number.
    """
    tid = coerce_snowflake(target_id)
    if tid is None:
        return None
    spec = KIND_SPECS.get(str(kind or "").strip().lower())
    if spec is not None and spec.target == "message":
        return f"zpráva `{tid}`"
    return f"<@{tid}>"


def web_log_entry(
    *,
    row_id: Any,
    kind: Any,
    status: Any,
    target_id: Any = None,
    requested_by: Any = None,
    requester_name: Any = None,
    reason: Any = None,
    error: Any = None,
    result: Any = None,
) -> dict[str, Any]:
    """
    One closed `bot_actions` row -> the data for an admin channel embed.

    Pure function: returns only data (``service``, ``title``, ``description``,
    ``level``, ``fields``). The cog builds and sends the embed, so the shape can
    be tested without Discord and, more importantly, a send failure never gets
    mixed up with computing what to send.
    """
    name = str(kind or "").strip().lower()
    state = str(status or "").strip().lower()
    label = kind_label(name) if name in KIND_SET else (name or "neznámá akce")
    prefix = _TITLE_PREFIXES.get(state, "🌐 Zásah z webu")
    actor = coerce_snowflake(requested_by)
    who = _single_line(requester_name) or (str(actor) if actor else "neznámý")

    target = target_label(name, target_id)
    tid = coerce_snowflake(target_id)
    target_text = target or "(server)"

    fields: dict[str, str] = {
        # First field, because it is the only thing this embed says beyond the
        # slash command version: nobody on Discord did this.
        "Zdroj": f"🌐 web (administrace) · požadavek `#{row_id}`",
        "Akce": f"{label} (`{name or '?'}`)",
        "Moderátor": (f"<@{actor}> ({who})" if actor else who),
    }
    if target is not None:
        fields["Cíl"] = f"{target} (`{tid}`)"
    fields["Důvod"] = (_single_line(reason) or "n/a")[:FIELD_LIMIT]
    fields["Stav"] = STATUS_WORDS.get(state, state or "?")
    if state == STATUS_REFUSED:
        fields["Proč odmítnuto"] = (_single_line(error) or "bez vysvětlení")[:FIELD_LIMIT]
    elif state == STATUS_FAILED:
        fields["Chyba"] = (_single_line(error) or "bez popisu")[:FIELD_LIMIT]
    else:
        fields["Výsledek"] = result_summary(result)

    return {
        "service": WEB_LOG_SERVICE,
        "title": f"{prefix}: {label} · #{row_id}",
        "description": f"<@{actor}> (web) → {target_text}" if actor else f"web → {target_text}",
        "level": web_log_level(state, name),
        "fields": fields,
    }
