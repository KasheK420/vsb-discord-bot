# bot/utils/vsb_katalog.py
#
# Grounding the AI chat with data from the VŠB catalog (schema ``web``, filled by
# the separate crawler py_vsb_crawler: ~2,700 subjects with syllabi, 1,500 teachers).
#
# SCHEMA BOUNDARY: the ``web`` schema belongs to the web and the crawler; by
# agreement the bot does NOT WRITE to it. This module does SELECT only - it mirrors
# the same exception the web has for reading bot tables (xp_stats, bot_logs...).
# If a write ever needs to come from here, it belongs in the contract, not here.
#
# WHY THIS WAY AND NOT "TRAINING"
# -------------------------------
# Fine-tuning a model on the catalog is not cheap and would go stale with every
# crawler run. Instead, candidates are extracted from the message text (subject
# code ``470-2110``, abbreviation ``MA1``), looked up in the DB, and a few facts
# are inserted into the system prompt next to the KB ("RELEVANTNÍ INFO ZE
# SERVERU"). The model then answers over fresh data and has no reason to make
# things up.
#
# TOKEN DISCIPLINE: at most 2 subjects per message, annotation trimmed to ~600
# characters, completion requirements to ~350. The whole block stays under ~300
# tokens.
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

#: Subject code - "470-2110". The most reliable signal, always goes into the query.
_RE_CODE = re.compile(r"\b(\d{3}-\d{4})\b")

#: Subject abbreviation candidate. Two forms, both as whole words:
#:   - uppercase (MA1, ZZD, UDBS) - acronyms are not otherwise written in a normal sentence,
#:   - lowercase but with a digit (ma1, bps2) - how students write abbreviations in chat.
#: A purely lowercase word without a digit (e.g. "ale") is NOT a candidate - false
#: matches with common words would pull random subjects into the prompt.
_RE_ABBR_UPPER = re.compile(r"\b([A-Z][A-Z0-9]{1,7})\b")
_RE_ABBR_DIGIT = re.compile(r"\b([a-zA-Z][a-zA-Z0-9]{0,6}\d)\b")

#: Abbreviations that in chat almost always mean something other than a subject.
_ABBR_STOPLIST = {"OK", "AI", "IT", "DIK", "BTW", "IMO", "LOL", "WTF", "OMG", "DM", "XP", "GG"}

MAX_SUBJECTS = 2
MAX_ANOTACE = 600
MAX_PODMINKY = 350


def extract_candidates(text: str) -> tuple[list[str], list[str]]:
    """(codes, abbreviations) from the message text. Pure function for testability."""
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
            # The subject code was already caught by the more precise branch; "470"
            # from it is not an abbreviation.
            if token.isdigit():
                continue
            abbrs.append(token)
    return codes[:MAX_SUBJECTS], abbrs[:6]


def _fact_line(row: dict[str, Any]) -> str:
    """One subject -> a compact block of facts for the prompt."""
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
# People and study office (web.people, web.study_office_hours - people crawler)
# --------------------------------------------------------------------------- #

#: A query about a person is recognized by intent, not by name - otherwise
#: anything capitalized would be looked up in every message.
_RE_PERSON_INTENT = re.compile(
    r"kde\s+sed[ií]|kancelá[řr]|mail\s+na|e-?mail\s+na|kontakt\s+na|telefon\s+na|"
    r"číslo\s+na|cislo\s+na|jak\s+se\s+ozvat",
    re.IGNORECASE,
)

#: "studijko/studijní oddělení na FEI" -> office hours.
_RE_OFFICE_INTENT = re.compile(r"studijk|studijn[ií]\s+odd[ěe]len[ií]", re.IGNORECASE)
_RE_FACULTY = re.compile(r"\b(HGF|FMT|FS|EKF|FEI|FAST|FBI)\b", re.IGNORECASE)

_DNY = {1: "po", 2: "út", 3: "st", 4: "čt", 5: "pá"}


def extract_person_query(text: str) -> str | None:
    """Last capitalized words after the intent phrase ≈ the surname being sought."""
    if not isinstance(text, str) or not _RE_PERSON_INTENT.search(text):
        return None
    # capitalized words outside the start of a sentence, or the word right after
    # the intent phrase (students also write "mail na krátkého" in lowercase)
    m = _RE_PERSON_INTENT.search(text)
    za = text[m.end() :].strip()
    kandidat = re.split(r"[\s,.?!]+", za, maxsplit=1)[0] if za else ""
    kandidat = kandidat.strip("„“\"'")
    if len(kandidat) >= 3:
        return kandidat[:60]
    return None


async def people_grounding(pool, text: str) -> str | None:
    """
    Staff contact ("kde sedí Gajdoš?", "mail na Krátkého?").

    Fuzzy via trigram - students write "kratky" without diacritics and in the
    genitive case ("na Krátkého"), hence similarity, not equality. Without an
    office number the answer is the contact, not silence (only ~600 of 2,500
    people have one).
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
    """Study office hours ("kdy má otevřeno studijko na FEI")."""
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
    Facts about subjects mentioned in the message, or None.

    Never raises - grounding is a bonus and a DB error must not take down the chat.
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
    except Exception as e:  # web schema may not exist (fresh DB without the crawler)
        logger.debug("subject_grounding failed (non-fatal): %s", e)
        return None
    if not rows:
        return None
    return "\n".join(_fact_line(dict(r)) for r in rows)
