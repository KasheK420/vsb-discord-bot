# bot/utils/vsb_katalog.py
#
# Groundování AI chatu daty z VŠB katalogu (schéma ``web``, plní ho samostatný
# crawler py_vsb_crawler: ~2 700 předmětů se syllaby, 1 500 vyučujících).
#
# HRANICE SCHÉMAT: schéma ``web`` patří webu a crawleru; bot do něj podle
# dohody NEZAPISUJE. Tenhle modul dělá výhradně SELECT — je to zrcadlo téže
# výjimky, kterou má web pro čtení botích tabulek (xp_stats, bot_logs…).
# Kdyby odsud někdy měl vzejít zápis, patří do kontraktu, ne sem.
#
# PROČ TAKHLE, A NE „TRÉNINK"
# ---------------------------
# Dotrénovat model na katalog nejde levně a zastaralo by to s každým během
# crawleru. Místo toho se z textu zprávy vytáhnou kandidáti (kód předmětu
# ``470-2110``, zkratka ``MA1``), dohledají se v DB a pár faktů se vloží do
# system promptu vedle KB („RELEVANTNÍ INFO ZE SERVERU"). Model pak odpovídá
# nad čerstvými daty a nemá důvod si vymýšlet.
#
# TOKENOVÁ KÁZEŇ: nejvýš 2 předměty na zprávu, anotace ořezaná na ~600 znaků,
# podmínky absolvování na ~350. Celý blok je tedy do ~300 tokenů.
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

#: Kód předmětu — „470-2110". Nejjistější signál, jde vždycky do dotazu.
_RE_CODE = re.compile(r"\b(\d{3}-\d{4})\b")

#: Kandidát na zkratku předmětu. Dva tvary, oba jako celá slova:
#:   - velkými písmeny (MA1, ZZD, UDBS) — akronymy se v běžné větě jinak nepíšou,
#:   - malými, ale s číslicí (ma1, bps2) — tak zkratky píše student v chatu.
#: Čistě malé slovo bez číslice (např. „ale") kandidát NENÍ — falešné shody
#: s obecnými slovy by tahaly do promptu náhodné předměty.
_RE_ABBR_UPPER = re.compile(r"\b([A-Z][A-Z0-9]{1,7})\b")
_RE_ABBR_DIGIT = re.compile(r"\b([a-zA-Z][a-zA-Z0-9]{0,6}\d)\b")

#: Zkratky, které jsou v chatu skoro vždycky něco jiného než předmět.
_ABBR_STOPLIST = {"OK", "AI", "IT", "DIK", "BTW", "IMO", "LOL", "WTF", "OMG", "DM", "XP", "GG"}

MAX_SUBJECTS = 2
MAX_ANOTACE = 600
MAX_PODMINKY = 350


def extract_candidates(text: str) -> tuple[list[str], list[str]]:
    """(kódy, zkratky) z textu zprávy. Čistá funkce kvůli testům."""
    if not isinstance(text, str) or not text:
        return [], []
    codes: list[str] = []
    for m in _RE_CODE.finditer(text):
        if m.group(1) not in codes:
            codes.append(m.group(1))
    abbrs: list[str] = []
    for rx in (_RE_ABBR_UPPER, _RE_ABBR_DIGIT):
        for m in rx.finditer(text):
            token = m.group(1).upper()
            if token in _ABBR_STOPLIST or token in abbrs:
                continue
            # Kód předmětu už chytla přesnější větev; „470" z něj není zkratka.
            if token.isdigit():
                continue
            abbrs.append(token)
    return codes[:MAX_SUBJECTS], abbrs[:6]


def _fact_line(row: dict[str, Any]) -> str:
    """Jeden předmět → kompaktní blok faktů pro prompt."""
    abbr = f" ({row['abbr']})" if row.get("abbr") else ""
    head = f"- Předmět {row['code']}{abbr} {row['name']}"
    bits: list[str] = []
    if row.get("department"):
        bits.append(f"katedra {row['department']}")
    if row.get("guarantor"):
        bits.append(f"garant {row['guarantor']}")
    if row.get("credits_default") is not None:
        bits.append(f"obvykle {row['credits_default']} kreditů")
    if row.get("discontinued_year"):
        bits.append(f"POZOR: zrušený ({row['discontinued_year']})")
    if bits:
        head += " — " + ", ".join(str(b) for b in bits)
    lines = [head]
    anotace = (row.get("anotace") or "").strip()
    if anotace:
        lines.append(f"  Anotace: {anotace[:MAX_ANOTACE]}")
    podminky = (row.get("podminky") or "").strip()
    if podminky:
        lines.append(f"  Podmínky absolvování: {podminky[:MAX_PODMINKY]}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Lidé a studijní oddělení (web.people, web.study_office_hours — people crawler)
# --------------------------------------------------------------------------- #

#: Dotaz na člověka poznáme podle záměru, ne podle jména — jinak by se
#: v každé zprávě hledalo cokoli s velkým písmenem.
_RE_PERSON_INTENT = re.compile(
    r"kde\s+sed[ií]|kancelá[řr]|mail\s+na|e-?mail\s+na|kontakt\s+na|telefon\s+na|"
    r"číslo\s+na|cislo\s+na|jak\s+se\s+ozvat",
    re.IGNORECASE,
)

#: „studijko/studijní oddělení na FEI" → úřední hodiny.
_RE_OFFICE_INTENT = re.compile(r"studijk|studijn[ií]\s+odd[ěe]len[ií]", re.IGNORECASE)
_RE_FACULTY = re.compile(r"\b(HGF|FMT|FS|EKF|FEI|FAST|FBI)\b", re.IGNORECASE)

_DNY = {1: "po", 2: "út", 3: "st", 4: "čt", 5: "pá"}


def extract_person_query(text: str) -> str | None:
    """Poslední slova s velkým písmenem po záměrové frázi ≈ hledané příjmení."""
    if not isinstance(text, str) or not _RE_PERSON_INTENT.search(text):
        return None
    # slova s velkým počátečním písmenem mimo začátek věty, nebo slovo hned
    # za záměrovou frází („mail na krátkého" píšou studenti i malými)
    m = _RE_PERSON_INTENT.search(text)
    za = text[m.end() :].strip()
    kandidat = re.split(r"[\s,.?!]+", za, maxsplit=1)[0] if za else ""
    kandidat = kandidat.strip("„“\"'")
    if len(kandidat) >= 3:
        return kandidat[:60]
    return None


async def people_grounding(pool, text: str) -> str | None:
    """
    Kontakt na zaměstnance („kde sedí Gajdoš?", „mail na Krátkého?").

    Fuzzy přes trigram — studenti píšou „kratky" bez diakritiky a ve 2. pádě
    („na Krátkého"), proto similarity, ne rovnost. Bez čísla kanceláře se
    odpovídá kontaktem, ne mlčením (má ho jen ~600 osob z 2 500).
    """
    if pool is None:
        return None
    dotaz = extract_person_query(text)
    if not dotaz:
        return None
    sql = """
        SELECT p.name, p.email, p.phone, p.office, p.agenda,
               (SELECT string_agg(DISTINCT ou.name, ', ')
                  FROM web.person_roles pr
                  JOIN web.org_units ou ON ou.id = pr.org_unit_id
                 WHERE pr.person_id = p.id) AS utvary
          FROM web.people p
         WHERE web.unaccent_lower(p.name) % web.unaccent_lower($1)
         ORDER BY similarity(web.unaccent_lower(p.name), web.unaccent_lower($1)) DESC
         LIMIT 2
    """
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, dotaz)
    except Exception as e:
        logger.debug("people_grounding failed (non-fatal): %s", e)
        return None
    if not rows:
        return None
    lines = []
    for r in rows:
        bits = []
        if r["office"]:
            bits.append(f"kancelář {r['office']}")
        if r["email"]:
            bits.append(r["email"])
        if r["phone"]:
            bits.append(r["phone"])
        if r["utvary"]:
            bits.append(f"útvar: {r['utvary']}")
        line = f"- {r['name']}: " + (", ".join(bits) if bits else "kontakt neuveden")
        if not r["office"]:
            line += " (číslo kanceláře seznam neuvádí)"
        if r["agenda"]:
            line += f"; agenda: {r['agenda'][:200]}"
        lines.append(line)
    return "\n".join(lines)


async def office_hours_grounding(pool, text: str) -> str | None:
    """Úřední hodiny studijního oddělení („kdy má otevřeno studijko na FEI")."""
    if pool is None or not isinstance(text, str) or not _RE_OFFICE_INTENT.search(text):
        return None
    m = _RE_FACULTY.search(text)
    if not m:
        return None
    fak = m.group(1).upper()
    sql = """
        SELECT weekday, to_char(time_from, 'HH24:MI') AS od,
               to_char(time_to, 'HH24:MI') AS do, note
          FROM web.study_office_hours
         WHERE faculty_abbr = $1
         ORDER BY weekday, time_from
    """
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, fak)
    except Exception as e:
        logger.debug("office_hours_grounding failed (non-fatal): %s", e)
        return None
    if not rows:
        return None
    po_dnech: dict[int, list[str]] = {}
    for r in rows:
        blok = f"{r['od']}–{r['do']}" + (f" ({r['note']})" if r["note"] else "")
        po_dnech.setdefault(int(r["weekday"]), []).append(blok)
    rozpis = "; ".join(f"{_DNY[d]} {', '.join(b)}" for d, b in sorted(po_dnech.items()))
    return f"- Úřední hodiny studijního oddělení {fak}: {rozpis}"


async def subject_grounding(pool, text: str) -> str | None:
    """
    Fakta o předmětech zmíněných ve zprávě, nebo None.

    Nikdy nevyhazuje — groundování je bonus a chyba DB nesmí položit chat.
    """
    if pool is None:
        return None
    codes, abbrs = extract_candidates(text)
    if not codes and not abbrs:
        return None

    sql = """
        SELECT code, abbr, name, department, guarantor, credits_default,
               discontinued_year,
               syllabus->>'Anotace' AS anotace,
               syllabus->>'Podmínky absolvování předmětu' AS podminky
          FROM web.subjects
         WHERE code = ANY($1::text[])
            OR upper(coalesce(abbr, '')) = ANY($2::text[])
         ORDER BY (code = ANY($1::text[])) DESC, discontinued_year NULLS FIRST
         LIMIT $3
    """
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(sql, codes, abbrs, MAX_SUBJECTS)
    except Exception as e:  # schéma web nemusí existovat (čerstvá DB bez crawleru)
        logger.debug("subject_grounding failed (non-fatal): %s", e)
        return None
    if not rows:
        return None
    return "\n".join(_fact_line(dict(r)) for r in rows)
