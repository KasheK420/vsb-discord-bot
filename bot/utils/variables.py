# bot/utils/variables.py
#
# Dosazování proměnných do textů, které web napsal a bot posílá na Discord
# (kontrakt docs/2026-07-28-db-kontrakt-web.md §6).
#
# PROČ TO JE SAMOSTATNÝ, DISCORD-FREE MODUL
# -----------------------------------------
# Editor ve webu nabízí `{user}`, `{server}`, `{počet_členů}` a `{role}` a jeho
# náhled je dosazuje ukázkovými hodnotami. Do téhle chvíle je bot NEDOSAZOVAL —
# na Discord odešel doslovný text „{user}“. Tenhle modul tu díru zavírá a dělá
# to na jediném místě, aby se uvítací zpráva, plánovaná zpráva, odpověď na
# klíčové slovo i publikovaný panel chovaly stejně.
#
# TŘI PRAVIDLA, KTERÁ SE NESMÍ ZTRATIT
# ------------------------------------
#   1. NEZNÁMÁ PROMĚNNÁ ZŮSTÁVÁ DOSLOVA. `{tohle_neznám}` projde beze změny a
#      bez výjimky. Padat kvůli překlepu v textu, který má za pět vteřin uvítat
#      nového člena, je horší než poslat zprávu s viditelným zmetkem — a člověk
#      ten zmetek na Discordu uvidí a opraví, kdežto výjimku v logu ne.
#   2. `{{` a `}}` jsou literální `{` a `}`. Bez toho by nešlo napsat ukázku
#      JSONu ani vysvětlit v uvítací zprávě, jak se proměnné píšou.
#   3. Dosazení nikdy nesmí přetéct limit Discordu. Text se validuje PŘED
#      dosazením (jinak by se limit počítal z „{server}“ místo z názvu serveru),
#      takže se po dosazení ořezává — viz :func:`render_spec`.
#
# Modul je čistý: žádné discord.py, žádná databáze, jen text dovnitř a text ven.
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
# Slovník proměnných
# --------------------------------------------------------------------------- #

#: (kanonický token, k čemu je, ukázková hodnota pro náhled ve webu).
#: Web má stejný seznam v `src/app/administrace/panely/_payload.ts`; když se
#: tenhle pohne, musí se pohnout i tam — proto je i v kontraktu.
VARIABLES: tuple[tuple[str, str, str], ...] = (
    ("user", "zmínka na člověka, kterého se zpráva týká", "@student.novak"),
    ("server", "název serveru", "VŠB-TUO Discord"),
    ("počet_členů", "kolik lidí je na serveru", "2 480"),
    ("role", "role, které se zpráva týká", "@Ověřený student"),
)

#: Jen názvy, pro rychlou kontrolu ve validacích a v testech.
VARIABLE_NAMES: tuple[str, ...] = tuple(name for name, _, _ in VARIABLES)

#: Ukázkové hodnoty — používá je náhled a `/zpravy test` v botovi.
SAMPLE_VALUES: dict[str, str] = {name: sample for name, _, sample in VARIABLES}

# Jeden průchod textem: `{{`, `}}`, nebo `{jméno}`. Jméno nesmí obsahovat
# složené závorky ani konec řádku a je omezené na 64 znaků — jinak by se za
# proměnnou dal považovat i celý blok JSONu vlepený do popisu embedu.
_TOKEN_RE = re.compile(r"\{\{|\}\}|\{([^{}\r\n]{0,64})\}")


def normalize_name(name: str) -> str:
    """
    Klíč, pod kterým se proměnná hledá.

    Sjednocuje tři věci, na kterých by se jinak dosazení rozbilo: velikost
    písmen (`{Server}`), mezery uvnitř závorek (`{ server }`) a diakritiku
    (`{pocet_clenu}` vs `{počet_členů}`). Diakritika se odstraňuje rozkladem
    NFKD, takže „počet_členů“ i „POCET_CLENU“ skončí na `pocet_clenu`.

    Používá se na OBĚ strany — na token v textu i na klíč v kontextu — takže je
    jedno, jak proměnnou napsal web a jak ji pojmenoval bot.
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
    Sestaví kontext dosazování; hodnoty `None` se VYNECHÁVAJÍ.

    Vynechání není detail: proměnná bez hodnoty zůstane v textu doslova, takže
    `{user}` v panelu (který nemá adresáta) zůstane vidět jako `{user}` a je
    okamžitě jasné, že tam nepatří. Kdyby se místo toho dosadila prázdnota,
    věta by se tiše rozpadla a nikdo by nevěděl proč.
    """
    out: dict[str, str] = {}
    if user is not None:
        out["user"] = str(user)
    if server is not None:
        out["server"] = str(server)
    if member_count is not None:
        # Tisíce se oddělují úzkou mezerou (U+00A0), jak je česky zvykem;
        # „2 480“ se na Discordu nezalomí uprostřed čísla.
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
# Dosazení do textu
# --------------------------------------------------------------------------- #


def render(text: Any, values: dict[str, Any] | None, *, limit: int | None = None) -> str:
    """
    Dosadí proměnné do jednoho textu.

    Nikdy nevyhazuje výjimku a nikdy nevrací `None`: cokoli, co není text, se
    vrátí jako prázdný řetězec, protože volající tenhle výsledek rovnou strká
    do embedu.

    ``limit`` ořízne VÝSLEDEK. Zdrojový text prošel validací před dosazením,
    takže délka po dosazení je jediné místo, kde se limit ještě dá uhlídat.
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
        # Neznámá proměnná -> původní zápis beze změny (pravidlo 1).
        return table.get(name, whole)

    out = _TOKEN_RE.sub(swap, text)
    if limit is not None and len(out) > limit:
        out = out[:limit]
    return out


def has_variables(text: Any) -> bool:
    """Je v textu aspoň jedna proměnná (i neznámá)? Escapované `{{` se nepočítá."""
    if not isinstance(text, str) or not text:
        return False
    return any(m.group(1) is not None for m in _TOKEN_RE.finditer(text))


def unknown_names(text: Any, values: dict[str, Any] | None = None) -> list[str]:
    """
    Proměnné, které v textu jsou, ale kontext (nebo slovník) je nezná.

    Slouží varování ve webu a v logu bota — ne k odmítnutí zprávy. Vrací je
    v pořadí prvního výskytu, bez duplicit, v původním zápisu.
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
# Dosazení do celé zprávy
# --------------------------------------------------------------------------- #


def render_embed(embed: dict[str, Any] | None, values: dict[str, Any] | None) -> dict[str, Any] | None:
    """
    Dosadí proměnné do všech TEXTŮ embedu (ne do adres).

    Adresy se schválně nedosazují: `{user}` uvnitř URL by po dosazení „@někdo“
    přestala být platnou adresou a Discord by celý embed odmítl čtyřistovkou,
    kterou nikdo nepřečte. Kdo chce proměnnou v odkazu, patří to do textu.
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
            {
                **f,
                "name": render(f.get("name"), values, limit=MAX_FIELD_NAME),
                "value": render(f.get("value"), values, limit=MAX_FIELD_VALUE),
            }
            if isinstance(f, dict)
            else f
            for f in fields
        ]
    return out


def render_spec(spec: dict[str, Any], values: dict[str, Any] | None) -> dict[str, Any]:
    """
    Dosadí proměnné do zvalidovaného specu (výstup ``panel_payload.validate_payload``).

    Pořadí je dané a nedá se prohodit: NEJDŘÍV validace, POTOM dosazení. Kdyby
    se dosazovalo dřív, počítal by se limit nadpisu z „{server}“ (osm znaků)
    místo z názvu serveru a text by prošel validací, aby ho pak odmítl Discord.
    Proto se tady všechno rovnou ořezává na limity z kontraktu.

    Vrací NOVÝ spec; vstup se nemění, aby se stejný spec dal použít znovu
    s jiným kontextem (třeba pro jiného člena).
    """
    if not isinstance(spec, dict):
        return {}
    if not values:
        # Bez kontextu se nedá nic dosadit — vracíme vstup beze změny, ať se
        # ani neplýtvá procházením řádků.
        return spec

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
                new_row["placeholder"] = render(
                    row["placeholder"], values, limit=MAX_PLACEHOLDER
                )
            new_row["options"] = [
                {
                    **o,
                    "label": render(o.get("label"), values, limit=MAX_SELECT_LABEL),
                    "description": (
                        render(o["description"], values, limit=MAX_SELECT_DESCRIPTION)
                        if o.get("description")
                        else o.get("description")
                    ),
                }
                if isinstance(o, dict)
                else o
                for o in row.get("options") or []
            ]
            rows.append(new_row)
            continue

        new_row = dict(row)
        new_row["buttons"] = [
            {**b, "label": render(b.get("label"), values, limit=MAX_BUTTON_LABEL)}
            if isinstance(b, dict)
            else b
            for b in row.get("buttons") or []
        ]
        rows.append(new_row)
    out["rows"] = rows
    return out
