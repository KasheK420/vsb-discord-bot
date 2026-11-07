# bot/utils/messages_config.py
#
# The ``messages`` section in `bot_config` (contract docs/2026-07-28-db-kontrakt-web.md
# §3.2): welcome and goodbye messages, automatic roles on join and keyword
# reactions.
#
# SAME PATTERN AS `economy`
# -------------------------
# The cog registers the section via ``BotConfigService.register_defaults``, which
# puts the key on the overlay whitelist and also into the `effective.*` mirror, so
# the web sees what the bot actually uses. This module is the pure part: it takes
# whatever the web wrote and returns a complete, safe configuration. It never
# raises and never returns a half-filled dict, so callers can index it without
# `.get()`.
#
# DEFAULTS = EVERYTHING OFF
# -------------------------
# The bot runs in production and this section can post messages to public
# channels and hand out roles. If anything were "sensibly" enabled right after
# deployment, the server's behaviour would change without anyone deciding so.
# Every switch is therefore ``false`` and every list empty; only the web turns
# them on.
from __future__ import annotations

import re
from typing import Any

from .panel_payload import describe_errors, validate_payload

# --------------------------------------------------------------------------- #
# Defaults
# --------------------------------------------------------------------------- #

MESSAGES_DEFAULTS: dict[str, Any] = {
    "welcome": {
        "enabled": False,
        "channel_id": 0,  # 0 = not set; nothing is sent without a channel
        "ping_user": True,  # mention in `content` so a notification arrives
        "replaces_poem": True,  # an enabled custom welcome silences the AI poem
        "dm": False,  # also send as a direct message
        "payload": {},  # shape per §5.1 (without `components`)
    },
    "goodbye": {
        "enabled": False,
        "channel_id": 0,
        "replaces_poem": True,
        "payload": {},
    },
    "autorole": {
        "enabled": False,
        "role_ids": [],
        # Roles for newly joined BOTS. They used to live in their own table
        # `autorole_config.bot_role_ids` and a different cog handed them out; since
        # the unification (see `merge_legacy_autoroles`) this is the only source of truth.
        "bot_role_ids": [],
        # true = roles are not given on join but only once the person gets one
        # of the verification roles. An empty `verified_role_ids` means "the ones
        # the bot knows from the verification config".
        "verified_only": False,
        "verified_role_ids": [],
        "delay_sec": 0,  # 0 = immediately; otherwise wait (against join-and-leave waves)
        "skip_bots": True,  # true = newly joined bots get nothing
    },
    "keywords": {
        "enabled": False,
        "rules": [],
    },
    # Custom text commands ("!odkazy" -> a prepared reply). Prefix-based, not
    # slash: slash commands are registered with Discord under a sync rate limit,
    # so a change from the web would take up to an hour to show and a broken
    # registration would take down ALL of the bot's commands. on_message reads
    # the prefix immediately.
    "commands": {
        "enabled": False,
        "prefix": "!",
        "rules": [],
    },
}

#: Shape of one keyword rule — documentation and default values.
KEYWORD_RULE_DEFAULTS: dict[str, Any] = {
    "id": "",
    "enabled": True,
    "match": "contains",  # contains | word | regex
    "pattern": "",
    "case_sensitive": False,
    "cooldown_sec": 60,  # per (rule, channel)
    "channels": [],  # empty = everywhere
    "ignore_channels": [],
    "reply": {},  # payload per §5.1 (without `components`)
    "reaction": "",  # unicode emoji or <:name:id>
    "delete_message": False,
    "ignore_bots": True,
}

#: Shape of one custom command — documentation and default values.
COMMAND_RULE_DEFAULTS: dict[str, Any] = {
    "id": "",
    "enabled": True,
    "name": "",  # word after the prefix; empty = `id` is used
    "reply": {},  # payload per §5.1 (without `components`) — required
    "dm": False,  # reply in a direct message instead of the channel
    "delete_invocation": False,  # delete the message with the command
    "channels": [],  # empty = everywhere
    "ignore_channels": [],
    "cooldown_sec": 5,  # per (command, channel)
    "ignore_bots": True,
}

MATCH_KINDS = ("contains", "word", "regex")

# Limits — a bad value from the web is clamped, it never takes the bot down.
MAX_ROLE_IDS = 25
MAX_RULES = 50
MAX_CHANNELS = 50
MAX_PATTERN = 500
MAX_COOLDOWN_SEC = 86_400
MAX_DELAY_SEC = 3_600
#: Protection against catastrophic backtracking: the regex runs on message text
#: truncated to this many characters.
MAX_SCAN_CHARS = 4_000

_RE_RULE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
#: Command name: what people type after the prefix. Short and nothing wild —
#: `!odkazy`, `!wifi`, `!zkousky-2026`.
_RE_COMMAND_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_COMMAND_PREFIX = 3


# --------------------------------------------------------------------------- #
# Coercion
# --------------------------------------------------------------------------- #


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on", "ano"):
            return True
        if low in ("0", "false", "no", "off", "ne"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int(value: Any, default: int, *, lo: int, hi: int) -> int:
    try:
        if isinstance(value, bool):
            raise TypeError
        out = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, out))


def _as_snowflake(value: Any) -> int | None:
    """Discord id from a number or from text (JSON precision). 0 and negative = not set."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        out = int(value.strip())
        return out if out > 0 else None
    return None


def _id_list(value: Any, limit: int) -> list[int]:
    """List of Discord ids; junk is silently dropped, order and uniqueness are kept."""
    if not isinstance(value, list):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for item in value[: limit * 4]:
        sid = _as_snowflake(item)
        if sid is None or sid in seen:
            continue
        seen.add(sid)
        out.append(sid)
        if len(out) >= limit:
            break
    return out


def _section(raw: Any, key: str) -> dict[str, Any]:
    sub = (raw or {}).get(key) if isinstance(raw, dict) else None
    return sub if isinstance(sub, dict) else {}


# --------------------------------------------------------------------------- #
# Message payload
# --------------------------------------------------------------------------- #


def validate_message_payload(raw: Any, *, where: str) -> tuple[dict[str, Any] | None, list[str]]:
    """
    Validate a message payload with the same rules as panels (§5.1).

    Two deviations from panels, both intentional:

      * ``panel_id`` is not supplied — ``where`` is used instead (e.g. ``msg-welcome``),
        so nobody has to invent one and it cannot collide with panels;
      * ``components`` are REJECTED. A button on a welcome message would need a
        persistent view, and those live their own life in `web_panels_cog`. A role
        panel is published with the panel editor, not the welcome message;
        pretending otherwise would mean buttons that stop responding after a bot
        restart.
    """
    if not isinstance(raw, dict) or not raw:
        return None, [f"{where}: zpráva není vyplněná."]
    if raw.get("components"):
        return None, [f"{where}: zpráva nesmí mít tlačítka ani menu — na to je editor panelů."]

    spec, errors = validate_payload({**raw, "panel_id": where, "components": []})
    if spec is None:
        return None, errors
    return spec, []


# --------------------------------------------------------------------------- #
# Keyword rules
# --------------------------------------------------------------------------- #


def normalize_keyword_rule(raw: Any, index: int) -> tuple[dict[str, Any] | None, str | None]:
    """
    One rule -> (normalized rule, error).

    The error is a Czech sentence for the log; in that case the rule is skipped
    and the REST of the rules keep running. One mangled rule must not disable the
    whole feature — that is exactly the kind of failure nobody notices for a week.
    """
    where = f"klíčová slova, pravidlo #{index + 1}"
    if not isinstance(raw, dict):
        return None, f"{where}: není objekt."

    rule_id = str(raw.get("id") or "").strip().lower()
    if not _RE_RULE_ID.match(rule_id):
        return None, f"{where}: chybí platné `id` (malá písmena, číslice, pomlčka, max 40 znaků)."

    match = str(raw.get("match") or "contains").strip().lower()
    if match not in MATCH_KINDS:
        return None, f"{where} ({rule_id}): neznámý typ shody {match!r}."

    pattern = str(raw.get("pattern") or "")
    if not pattern.strip():
        return None, f"{where} ({rule_id}): prázdný vzor."
    if len(pattern) > MAX_PATTERN:
        return None, f"{where} ({rule_id}): vzor má {len(pattern)} znaků, limit je {MAX_PATTERN}."

    reply_raw = raw.get("reply")
    reaction = str(raw.get("reaction") or "").strip()
    delete_message = _as_bool(raw.get("delete_message"), False)

    reply_spec: dict[str, Any] | None = None
    if isinstance(reply_raw, dict) and reply_raw:
        reply_spec, errors = validate_message_payload(reply_raw, where=f"kw-{rule_id}")
        if reply_spec is None:
            return None, f"{where} ({rule_id}): {describe_errors(errors, limit=3)}"

    if reply_spec is None and not reaction and not delete_message:
        return None, f"{where} ({rule_id}): pravidlo nic nedělá — chybí odpověď i reakce."

    return {
        "id": rule_id,
        "enabled": _as_bool(raw.get("enabled"), True),
        "match": match,
        "pattern": pattern,
        "case_sensitive": _as_bool(raw.get("case_sensitive"), False),
        "cooldown_sec": _as_int(raw.get("cooldown_sec"), 60, lo=0, hi=MAX_COOLDOWN_SEC),
        "channels": _id_list(raw.get("channels"), MAX_CHANNELS),
        "ignore_channels": _id_list(raw.get("ignore_channels"), MAX_CHANNELS),
        "reply": reply_spec,
        "reaction": reaction[:64],
        "delete_message": delete_message,
        "ignore_bots": _as_bool(raw.get("ignore_bots"), True),
    }, None


def compile_pattern(rule: dict[str, Any]) -> tuple[re.Pattern[str] | None, str | None]:
    """
    Pattern -> compiled regular expression (or an error).

    Three match types, all ending up as a regex so matching has a single code path:

      * ``contains`` — the pattern is escaped and searched anywhere in the text;
      * ``word``     — like contains, but bounded by `\\b`, so "ban" does not
        match "banán" (and more importantly: "kokos" does not match what
        everyone has in mind);
      * ``regex``    — the pattern as is. An invalid regex = a skipped rule and a
        log line, not a crash of the loop that runs over every message on the server.
    """
    flags = 0 if rule.get("case_sensitive") else re.IGNORECASE
    pattern = str(rule.get("pattern") or "")
    kind = rule.get("match")
    try:
        if kind == "regex":
            return re.compile(pattern, flags), None
        escaped = re.escape(pattern.strip())
        if kind == "word":
            return re.compile(rf"(?<!\w){escaped}(?!\w)", flags), None
        return re.compile(escaped, flags), None
    except re.error as e:
        return None, f"pravidlo {rule.get('id')!r}: vadný regulární výraz ({e})."


def compile_keyword_rules(rules: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """
    List of rules -> (usable rules with a compiled pattern, errors).

    Called on every config reload, not on every message: compiling a regex is
    expensive and thousands of messages arrive every day.
    """
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    seen: set[str] = set()

    if not isinstance(rules, list):
        return out, problems

    for i, raw in enumerate(rules[: MAX_RULES * 2]):
        rule, error = normalize_keyword_rule(raw, i)
        if rule is None:
            problems.append(error or "neznámá chyba pravidla")
            continue
        if rule["id"] in seen:
            problems.append(f"pravidlo {rule['id']!r} je v seznamu dvakrát — druhé se ignoruje.")
            continue
        compiled, error = compile_pattern(rule)
        if compiled is None:
            problems.append(error or "neznámá chyba vzoru")
            continue
        seen.add(rule["id"])
        out.append({**rule, "regex": compiled})
        if len(out) >= MAX_RULES:
            break
    return out, problems


def rule_applies(rule: dict[str, Any], *, channel_id: int, author_is_bot: bool) -> bool:
    """Does the rule apply in this channel and for this author? (pure function)"""
    if not rule.get("enabled", True):
        return False
    if author_is_bot and rule.get("ignore_bots", True):
        return False
    if rule.get("ignore_channels") and channel_id in rule["ignore_channels"]:
        return False
    allowed = rule.get("channels") or []
    return not allowed or channel_id in allowed


def rule_matches(rule: dict[str, Any], content: str) -> bool:
    """
    Does the rule match the message text?

    The text is truncated to :data:`MAX_SCAN_CHARS`. A regex from the web may be
    written so that it runs exponentially long on long input; the cap turns "the
    bot hangs" into, at worst, "the end of a long message is not searched".
    """
    regex = rule.get("regex")
    if regex is None or not isinstance(content, str) or not content:
        return False
    try:
        return regex.search(content[:MAX_SCAN_CHARS]) is not None
    except Exception:  # pragma: no cover - re.error at match time is exotic
        return False


# --------------------------------------------------------------------------- #
# Custom commands
# --------------------------------------------------------------------------- #


def sanitize_command_prefix(raw: Any) -> str:
    """
    Command prefix: 1–3 characters, no spaces and no `@`/`#` (a mention or channel
    at the start of a message must not be a command). Anything unusable falls back
    to `!` — an empty prefix would mean EVERY message on the server is a command
    attempt.
    """
    text = str(raw or "").strip()
    if not text or len(text) > MAX_COMMAND_PREFIX:
        return "!"
    if any(ch.isspace() for ch in text) or text[0] in ("@", "#"):
        return "!"
    return text


def normalize_command_rule(raw: Any, index: int) -> tuple[dict[str, Any] | None, str | None]:
    """
    One command -> (normalized command, error). Same policy as for keywords:
    a broken command is skipped with a Czech sentence in the log, the rest of the
    list keeps running.
    """
    where = f"vlastní příkazy, příkaz #{index + 1}"
    if not isinstance(raw, dict):
        return None, f"{where}: není objekt."

    rule_id = str(raw.get("id") or "").strip().lower()
    if not _RE_RULE_ID.match(rule_id):
        return None, f"{where}: chybí platné `id` (malá písmena, číslice, pomlčka, max 40 znaků)."

    name = str(raw.get("name") or rule_id).strip().lower().lstrip("!/")
    if not _RE_COMMAND_NAME.match(name):
        return None, (
            f"{where} ({rule_id}): jméno příkazu musí mít 1–32 znaků "
            "(malá písmena, číslice, pomlčka, podtržítko)."
        )

    reply_raw = raw.get("reply")
    if not isinstance(reply_raw, dict) or not reply_raw:
        return None, f"{where} ({rule_id}): příkaz bez odpovědi nic nedělá — vyplň zprávu."
    reply_spec, errors = validate_message_payload(reply_raw, where=f"cmd-{rule_id}")
    if reply_spec is None:
        return None, f"{where} ({rule_id}): {describe_errors(errors, limit=3)}"

    return {
        "id": rule_id,
        "enabled": _as_bool(raw.get("enabled"), True),
        "name": name,
        "reply": reply_spec,
        "dm": _as_bool(raw.get("dm"), False),
        "delete_invocation": _as_bool(raw.get("delete_invocation"), False),
        "channels": _id_list(raw.get("channels"), MAX_CHANNELS),
        "ignore_channels": _id_list(raw.get("ignore_channels"), MAX_CHANNELS),
        "cooldown_sec": _as_int(raw.get("cooldown_sec"), 5, lo=0, hi=MAX_COOLDOWN_SEC),
        "ignore_bots": _as_bool(raw.get("ignore_bots"), True),
    }, None


def compile_command_rules(rules: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """
    List of commands -> (map name -> command, errors).

    A map, not a list: the command is looked up by the first word of the message,
    and that has to be O(1) — on_message runs over every message on the server.
    For a duplicate name the first occurrence wins; otherwise the second would
    silently override the first and nobody would know which one actually replies.
    """
    out: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    seen_ids: set[str] = set()

    if not isinstance(rules, list):
        return out, problems

    for i, raw in enumerate(rules[: MAX_RULES * 2]):
        rule, error = normalize_command_rule(raw, i)
        if rule is None:
            problems.append(error or "neznámá chyba příkazu")
            continue
        if rule["id"] in seen_ids:
            problems.append(f"příkaz {rule['id']!r} je v seznamu dvakrát — druhý se ignoruje.")
            continue
        if rule["name"] in out:
            problems.append(
                f"příkazy {out[rule['name']]['id']!r} a {rule['id']!r} mají stejné jméno "
                f"{rule['name']!r} — druhý se ignoruje."
            )
            continue
        seen_ids.add(rule["id"])
        out[rule["name"]] = rule
        if len(out) >= MAX_RULES:
            break
    return out, problems


def parse_command_invocation(content: Any, prefix: str) -> tuple[str, str] | None:
    """
    Message text -> (command name, arguments), or None.

    A pure function for the sake of tests: this decides what IS a command attempt.
    The arguments are the rest of the message after the name, stripped — they are
    substituted into the reply as `{args}`.
    """
    if not isinstance(content, str) or not prefix:
        return None
    text = content.strip()
    if not text.startswith(prefix):
        return None
    rest = text[len(prefix) :].strip()
    if not rest:
        return None
    head, _, tail = rest.partition(" ")
    name = head.strip().lower()
    if not _RE_COMMAND_NAME.match(name):
        return None
    return name, tail.strip()


# --------------------------------------------------------------------------- #
# Automatic roles — unifying two sources
# --------------------------------------------------------------------------- #
#
# WHY THIS FUNCTION EXISTS AT ALL
# -------------------------------
# Automatic roles had two INDEPENDENT sources running side by side: the
# `autorole_config` table (managed via `/autorole add`) and the
# `messages.autorole` section (managed from the web). A new member got the UNION
# of both. An admin who edited one of the lists therefore thought they were
# changing everything — while the other list kept handing out the role. That is
# exactly the kind of bug that surfaces a month later with nobody knowing why.
#
# From now on the config is the source of truth (it supports a delay,
# "only after verification" and an on/off switch). On startup the old table is
# dumped into the config once and emptied — an empty table is also proof that the
# migration ran, so no extra flag is needed that could be overwritten from the
# web by mistake.


def merge_legacy_autoroles(
    current: Any, *, legacy_human: Any, legacy_bot: Any
) -> dict[str, Any] | None:
    """
    Old table + current config -> patch for ``messages.autorole``.

    Returns ``None`` when there is nothing to migrate (the old table is empty).
    Otherwise returns ONLY the keys that should be written.

    The merge is a UNION, not a replacement: today roles are handed out from both
    sources, so anything other than a union would silently take away, on the first
    start, a role someone has been getting so far. For the same reason the section
    is switched on (``enabled: true``) — the old path had no switch, roles were
    simply handed out. Leaving it off would mean they stop being handed out.

    Order is kept: first what is already in the config, then what is added from
    the table.
    """
    cfg = normalize_messages_config(current if isinstance(current, dict) else {})["autorole"]
    human = _id_list(legacy_human, MAX_ROLE_IDS)
    bots = _id_list(legacy_bot, MAX_ROLE_IDS)
    if not human and not bots:
        return None

    patch: dict[str, Any] = {
        "role_ids": _id_list(list(cfg["role_ids"]) + human, MAX_ROLE_IDS),
        "bot_role_ids": _id_list(list(cfg["bot_role_ids"]) + bots, MAX_ROLE_IDS),
        "enabled": True,
    }
    if bots:
        # Bots have been getting the role so far; `skip_bots` would take it away
        # after the migration.
        patch["skip_bots"] = False
    return patch


# --------------------------------------------------------------------------- #
# Whole section
# --------------------------------------------------------------------------- #


def normalize_messages_config(raw: Any) -> dict[str, Any]:
    """
    Whatever the web wrote -> a complete and safe ``messages`` section.

    Message payloads are NOT validated against the spec here — they are just
    passed along as data. Validation happens only at send time, because until
    then the payload may be a work in progress: a half-written welcome message
    saved from the web must not break config loading for everything else.
    """
    d = MESSAGES_DEFAULTS
    raw = raw if isinstance(raw, dict) else {}

    welcome = _section(raw, "welcome")
    goodbye = _section(raw, "goodbye")
    autorole = _section(raw, "autorole")
    keywords = _section(raw, "keywords")
    commands = _section(raw, "commands")

    return {
        "welcome": {
            "enabled": _as_bool(welcome.get("enabled"), d["welcome"]["enabled"]),
            "channel_id": _as_snowflake(welcome.get("channel_id")) or 0,
            "ping_user": _as_bool(welcome.get("ping_user"), d["welcome"]["ping_user"]),
            "replaces_poem": _as_bool(welcome.get("replaces_poem"), d["welcome"]["replaces_poem"]),
            "dm": _as_bool(welcome.get("dm"), d["welcome"]["dm"]),
            "payload": welcome.get("payload") if isinstance(welcome.get("payload"), dict) else {},
        },
        "goodbye": {
            "enabled": _as_bool(goodbye.get("enabled"), d["goodbye"]["enabled"]),
            "channel_id": _as_snowflake(goodbye.get("channel_id")) or 0,
            "replaces_poem": _as_bool(goodbye.get("replaces_poem"), d["goodbye"]["replaces_poem"]),
            "payload": goodbye.get("payload") if isinstance(goodbye.get("payload"), dict) else {},
        },
        "autorole": {
            "enabled": _as_bool(autorole.get("enabled"), d["autorole"]["enabled"]),
            "role_ids": _id_list(autorole.get("role_ids"), MAX_ROLE_IDS),
            "bot_role_ids": _id_list(autorole.get("bot_role_ids"), MAX_ROLE_IDS),
            "verified_only": _as_bool(
                autorole.get("verified_only"), d["autorole"]["verified_only"]
            ),
            "verified_role_ids": _id_list(autorole.get("verified_role_ids"), MAX_ROLE_IDS),
            "delay_sec": _as_int(autorole.get("delay_sec"), 0, lo=0, hi=MAX_DELAY_SEC),
            "skip_bots": _as_bool(autorole.get("skip_bots"), d["autorole"]["skip_bots"]),
        },
        "keywords": {
            "enabled": _as_bool(keywords.get("enabled"), d["keywords"]["enabled"]),
            "rules": keywords.get("rules") if isinstance(keywords.get("rules"), list) else [],
        },
        "commands": {
            "enabled": _as_bool(commands.get("enabled"), d["commands"]["enabled"]),
            "prefix": sanitize_command_prefix(commands.get("prefix") or d["commands"]["prefix"]),
            "rules": commands.get("rules") if isinstance(commands.get("rules"), list) else [],
        },
    }
