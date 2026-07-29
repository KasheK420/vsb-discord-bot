# bot/utils/messages_config.py
#
# Sekce ``messages`` v `bot_config` (kontrakt docs/2026-07-28-db-kontrakt-web.md
# §3.2): uvítací a rozlučkové zprávy, automatické role při vstupu a reakce na
# klíčová slova.
#
# STEJNÝ VZOREC JAKO `economy`
# ---------------------------
# Cog si sekci zaregistruje přes ``BotConfigService.register_defaults``, čímž se
# klíč dostane do whitelistu overlay a zároveň do zrcadla `effective.*`, takže
# web vidí, co bot doopravdy používá. Tenhle modul je čistá část: bere, co web
# zapsal, a vrací úplnou a bezpečnou konfiguraci. Nikdy nevyhazuje výjimku a
# nikdy nevrací poloviční slovník — volající ho může indexovat bez `.get()`.
#
# DEFAULTY = VŠECHNO VYPNUTÉ
# --------------------------
# Bot běží v produkci a tahle sekce umí posílat zprávy do veřejných kanálů a
# rozdávat role. Kdyby cokoli bylo zapnuté „rozumně“ hned po nasazení, změnilo
# by se chování serveru bez toho, aby o tom kdokoli rozhodl. Každý vypínač je
# proto ``false`` a každý seznam prázdný; teprve web to zapne.
from __future__ import annotations

import re
from typing import Any

from .panel_payload import describe_errors, validate_payload

# --------------------------------------------------------------------------- #
# Defaulty
# --------------------------------------------------------------------------- #

MESSAGES_DEFAULTS: dict[str, Any] = {
    "welcome": {
        "enabled": False,
        "channel_id": 0,  # 0 = nenastaveno; bez kanálu se nic neposílá
        "ping_user": True,  # zmínka v `content`, aby přišla notifikace
        "replaces_poem": True,  # zapnutá vlastní uvítačka umlčí AI básničku
        "dm": False,  # poslat i do soukromé zprávy
        "payload": {},  # tvar podle §5.1 (bez `components`)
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
        # Role pro nově příchozí BOTY. Dřív žily ve vlastní tabulce
        # `autorole_config.bot_role_ids` a rozdával je jiný cog; od sjednocení
        # (viz `merge_legacy_autoroles`) je zdroj pravdy jenom tenhle.
        "bot_role_ids": [],
        # true = role se nedávají při vstupu, ale až když člověk získá některou
        # z ověřovacích rolí. Prázdný `verified_role_ids` znamená „ty, které
        # bot zná z konfigurace ověřování“.
        "verified_only": False,
        "verified_role_ids": [],
        "delay_sec": 0,  # 0 = hned; jinak počkat (proti join-and-leave vlnám)
        "skip_bots": True,  # true = nově příchozí boti nedostanou nic
    },
    "keywords": {
        "enabled": False,
        "rules": [],
    },
    # Vlastní textové příkazy („!odkazy" -> předpřipravená odpověď). Prefixové,
    # ne slash: slash příkazy se registrují u Discordu s ratelimitem na sync,
    # takže by se změna z webu projevovala až za hodinu a rozbitá registrace
    # by shodila VŠECHNY příkazy bota. Prefix čte on_message okamžitě.
    "commands": {
        "enabled": False,
        "prefix": "!",
        "rules": [],
    },
}

#: Tvar jednoho pravidla pro klíčová slova — dokumentace i výchozí hodnoty.
KEYWORD_RULE_DEFAULTS: dict[str, Any] = {
    "id": "",
    "enabled": True,
    "match": "contains",  # contains | word | regex
    "pattern": "",
    "case_sensitive": False,
    "cooldown_sec": 60,  # per (pravidlo, kanál)
    "channels": [],  # prázdné = všude
    "ignore_channels": [],
    "reply": {},  # payload podle §5.1 (bez `components`)
    "reaction": "",  # unicode emoji nebo <:name:id>
    "delete_message": False,
    "ignore_bots": True,
}

#: Tvar jednoho vlastního příkazu — dokumentace i výchozí hodnoty.
COMMAND_RULE_DEFAULTS: dict[str, Any] = {
    "id": "",
    "enabled": True,
    "name": "",  # slovo za prefixem; prázdné = použije se `id`
    "reply": {},  # payload podle §5.1 (bez `components`) — povinný
    "dm": False,  # odpověď do soukromé zprávy místo kanálu
    "delete_invocation": False,  # smazat zprávu s příkazem
    "channels": [],  # prázdné = všude
    "ignore_channels": [],
    "cooldown_sec": 5,  # per (příkaz, kanál)
    "ignore_bots": True,
}

MATCH_KINDS = ("contains", "word", "regex")

# Meze — špatná hodnota z webu se ořízne, nikdy neshodí bota.
MAX_ROLE_IDS = 25
MAX_RULES = 50
MAX_CHANNELS = 50
MAX_PATTERN = 500
MAX_COOLDOWN_SEC = 86_400
MAX_DELAY_SEC = 3_600
#: Ochrana proti katastrofickému backtrackingu: regex se pouští na text zprávy
#: omezený tímhle počtem znaků.
MAX_SCAN_CHARS = 4_000

_RE_RULE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
#: Jméno příkazu: to, co člověk píše za prefix. Krátké a bez divočiny —
#: `!odkazy`, `!wifi`, `!zkousky-2026`.
_RE_COMMAND_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MAX_COMMAND_PREFIX = 3


# --------------------------------------------------------------------------- #
# Koerce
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
    """Discord id z čísla i z textu (JSON přesnost). 0 a záporné = nenastaveno."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        out = int(value.strip())
        return out if out > 0 else None
    return None


def _id_list(value: Any, limit: int) -> list[int]:
    """Seznam Discord id; nesmysly se tiše zahazují, pořadí a unikátnost se drží."""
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
# Payload zprávy
# --------------------------------------------------------------------------- #


def validate_message_payload(raw: Any, *, where: str) -> tuple[dict[str, Any] | None, list[str]]:
    """
    Zvaliduje payload zprávy stejnými pravidly jako panely (§5.1).

    Dvě odchylky proti panelu, obě záměrné:

      * ``panel_id`` se nezadává — dosadí se ``where`` (např. ``msg-welcome``),
        aby se nemusel vymýšlet a nemohl se srazit s panely;
      * ``components`` se ODMÍTAJÍ. Tlačítko na uvítací zprávě by potřebovalo
        persistent view a to má vlastní život v `web_panels_cog`. Role panel se
        publikuje editorem panelů, ne uvítačkou; předstírat opak by znamenalo
        tlačítka, která po restartu bota přestanou reagovat.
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
# Pravidla na klíčová slova
# --------------------------------------------------------------------------- #


def normalize_keyword_rule(raw: Any, index: int) -> tuple[dict[str, Any] | None, str | None]:
    """
    Jedno pravidlo -> (normalizované pravidlo, chyba).

    Chyba je česká věta do logu; pravidlo se v tom případě přeskočí a ZBYTEK
    pravidel běží dál. Jedno zkomolené pravidlo nesmí vypnout celou funkci —
    to je přesně ten druh selhání, který se pozná až za týden.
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
    Vzor -> zkompilovaný regulární výraz (nebo chyba).

    Tři typy shody, všechny nakonec regexem, aby měl běh jedno místo:

      * ``contains`` — vzor se escapuje, hledá se kdekoli v textu;
      * ``word``     — jako contains, ale ohraničené `\\b`, takže „ban“
        nechytne „banán“ (a hlavně: „kokos“ nechytne to, co si každý domyslí);
      * ``regex``    — vzor jak je. Chybný regex = přeskočené pravidlo a řádek
        v logu, ne pád smyčky nad každou zprávou na serveru.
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
    Seznam pravidel -> (použitelná pravidla se zkompilovaným vzorem, chyby).

    Volá se při každém přenačtení konfigurace, ne při každé zprávě: kompilace
    regexu je drahá a zpráv chodí tisíce denně.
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
    """Platí pravidlo v tomhle kanálu a pro tohohle autora? (čistá funkce)"""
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
    Sedí pravidlo na text zprávy?

    Text se ořezává na :data:`MAX_SCAN_CHARS`. Regex z webu může být napsaný
    tak, že na dlouhém vstupu běží exponenciálně dlouho; strop dělá z „bot se
    zasekne“ nejhůř „konec dlouhé zprávy se neprohledá“.
    """
    regex = rule.get("regex")
    if regex is None or not isinstance(content, str) or not content:
        return False
    try:
        return regex.search(content[:MAX_SCAN_CHARS]) is not None
    except Exception:  # pragma: no cover - re.error at match time is exotic
        return False


# --------------------------------------------------------------------------- #
# Vlastní příkazy
# --------------------------------------------------------------------------- #


def sanitize_command_prefix(raw: Any) -> str:
    """
    Prefix příkazů: 1–3 znaky, žádné mezery a žádné `@`/`#` (zmínka nebo kanál
    na začátku zprávy nesmí být příkaz). Cokoli nepoužitelného spadne na `!` —
    prázdný prefix by znamenal, že KAŽDÁ zpráva na serveru je pokus o příkaz.
    """
    text = str(raw or "").strip()
    if not text or len(text) > MAX_COMMAND_PREFIX:
        return "!"
    if any(ch.isspace() for ch in text) or text[0] in ("@", "#"):
        return "!"
    return text


def normalize_command_rule(raw: Any, index: int) -> tuple[dict[str, Any] | None, str | None]:
    """
    Jeden příkaz -> (normalizovaný příkaz, chyba). Stejná politika jako
    u klíčových slov: vadný příkaz se přeskočí s českou větou do logu, zbytek
    seznamu běží dál.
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
    Seznam příkazů -> (mapa jméno -> příkaz, chyby).

    Mapa, ne seznam: příkaz se hledá podle prvního slova zprávy, a to se má
    stát O(1) — on_message běží nad každou zprávou na serveru. Duplicitní
    jméno vyhrává první výskyt; druhý by jinak tiše přebíjel první a nikdo by
    nevěděl, který z nich vlastně odpovídá.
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
    Text zprávy -> (jméno příkazu, argumenty), nebo None.

    Čistá funkce kvůli testům: tady se rozhoduje, co JE pokus o příkaz.
    Argumenty jsou zbytek zprávy za jménem, s ořezanými okraji — do odpovědi
    se dosazují jako `{args}`.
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
# Automatické role — sjednocení dvou zdrojů
# --------------------------------------------------------------------------- #
#
# PROČ TAHLE FUNKCE VŮBEC EXISTUJE
# --------------------------------
# Automatické role měly dva NEZÁVISLÉ zdroje, které běžely vedle sebe:
# tabulka `autorole_config` (spravovaná přes `/autorole add`) a sekce
# `messages.autorole` (spravovaná z webu). Nový člen dostal SOUČET obou.
# Admin, který jeden ze seznamů upravil, si tedy myslel, že mění všechno —
# a druhý seznam mu roli dál rozdával. To je přesně ten druh chyby, na kterou
# se přijde až za měsíc a nikdo netuší proč.
#
# Zdrojem pravdy je od teď konfigurace (umí odklad, „až po ověření“ i vypínač).
# Stará tabulka se při startu jednou vysype do konfigurace a vyprázdní —
# prázdná tabulka je zároveň důkaz, že migrace proběhla, takže není potřeba
# žádný další příznak, který by šel omylem přepsat z webu.


def merge_legacy_autoroles(
    current: Any, *, legacy_human: Any, legacy_bot: Any
) -> dict[str, Any] | None:
    """
    Stará tabulka + současná konfigurace -> patch pro ``messages.autorole``.

    Vrací ``None``, když není co migrovat (stará tabulka je prázdná). Jinak
    vrací JEN klíče, které se mají zapsat.

    Sjednocení je SOUČET, ne náhrada: dneska se rozdávají role z obou zdrojů,
    takže cokoli jiného než sjednocení by při prvním startu někomu tiše vzalo
    roli, kterou dosud dostával. Ze stejného důvodu se sekce zapíná
    (``enabled: true``) — stará cesta žádný vypínač neměla, role prostě
    padaly. Nechat ji vypnutou by znamenalo přestat je rozdávat.

    Pořadí se drží: nejdřív to, co už je v konfiguraci, pak dooplněné z tabulky.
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
        # Boti roli dosud dostávali; `skip_bots` by je o ni po migraci připravil.
        patch["skip_bots"] = False
    return patch


# --------------------------------------------------------------------------- #
# Celá sekce
# --------------------------------------------------------------------------- #


def normalize_messages_config(raw: Any) -> dict[str, Any]:
    """
    Cokoli, co web zapsal -> úplná a bezpečná sekce ``messages``.

    Payloady zpráv se tady NEVALIDUJÍ na spec — jen se prochází dál jako data.
    Validace se dělá až v okamžiku odeslání, protože do té doby se payload smí
    rozepisovat: rozdělaná uvítačka uložená z webu nesmí shodit načtení
    konfigurace pro všechno ostatní.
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
