"""
Unit tests for the AI chat's long-term per-user memory and catalog grounding.

Pure parts without Discord and without the DB:
  * parse_memory_json     - tolerant parsing of the cheap model's response,
  * format_user_memory    - the prompt block (and when there is none),
  * _MEMORY_CUES          - when memory is updated immediately,
  * build_vsb_chat_system_prompt(user_profile=…) - inserting the block,
  * vsb_katalog.extract_candidates - subject codes and abbreviations from text.

Run from the repository root:
    .venv/Scripts/python.exe -m pytest tests/test_ai_memory.py -v
"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.services.ai_service import AIService
from bot.utils.vsb_katalog import _fact_line, extract_candidates


def _service() -> AIService:
    svc = AIService.__new__(AIService)
    svc.user_memory = {}
    return svc


# --------------------------------------------------------------------------- #
# parse_memory_json
# --------------------------------------------------------------------------- #


def test_parse_memory_json_reads_profile_and_topics():
    out = AIService.parse_memory_json(
        'bla bla {"profil": "Tykat. Studuje FEI.", "temata": ["menza", "MA1"]} konec'
    )
    assert out == ("Tykat. Studuje FEI.", ["menza", "MA1"])


def test_parse_memory_json_survives_garbage():
    assert AIService.parse_memory_json("") is None
    assert AIService.parse_memory_json("nic tu neni") is None
    assert AIService.parse_memory_json('{"profil": 42}') is None
    assert AIService.parse_memory_json('{"spatny": "tvar"}') is None
    # topics of the wrong type -> empty, the profile is kept
    assert AIService.parse_memory_json('{"profil": "x", "temata": "ne-seznam"}') == ("x", [])


def test_parse_memory_json_clamps_sizes():
    dlouhy = "x" * 2000
    temat = [f"tema{i}" for i in range(30)]
    import json

    out = AIService.parse_memory_json(json.dumps({"profil": dlouhy, "temata": temat}))
    assert out is not None
    profil, temata = out
    assert len(profil) == AIService.MEMORY_MAX_PROFILE_CHARS
    assert len(temata) == AIService.MEMORY_MAX_TOPICS


# --------------------------------------------------------------------------- #
# format_user_memory + prompt
# --------------------------------------------------------------------------- #


def test_format_user_memory_empty_returns_none():
    svc = _service()
    assert svc.format_user_memory({"profile": "", "topics": []}) is None


def test_format_user_memory_joins_profile_and_topics():
    svc = _service()
    blok = svc.format_user_memory({"profile": "Tykat.", "topics": ["menza", "wifi"]})
    assert "Tykat." in blok
    assert "menza" in blok and "wifi" in blok


def test_system_prompt_includes_user_profile_block():
    svc = _service()
    prompt = svc.build_vsb_chat_system_prompt(
        language_code="cs", user_profile="Tykat. Studuje FEI."
    )
    assert "PAMĚŤ O TOMHLE UŽIVATELI" in prompt
    assert "Tykat. Studuje FEI." in prompt
    bez = svc.build_vsb_chat_system_prompt(language_code="cs", user_profile=None)
    assert "PAMĚŤ O TOMHLE UŽIVATELI" not in bez


def test_memory_cues_match_instructions_not_smalltalk():
    cues = AIService._MEMORY_CUES
    assert cues.search("Odteď mi tykej prosím")
    assert cues.search("pamatuj si, že studuju FEI")
    assert cues.search("oslovuj mě Majore")
    assert not cues.search("kdy je zkouška z MA1?")
    assert not cues.search("díky, to pomohlo")


# --------------------------------------------------------------------------- #
# vsb_katalog.extract_candidates
# --------------------------------------------------------------------------- #


def test_extract_candidates_finds_codes_and_abbrs():
    codes, abbrs = extract_candidates("Kdy se zapisuje 470-2110 a jak težká je MA1?")
    assert codes == ["470-2110"]
    assert "MA1" in abbrs


def test_extract_candidates_lowercase_abbr_needs_digit():
    _, abbrs = extract_candidates("jak tezka je ma1 a co bps2")
    assert "MA1" in abbrs and "BPS2" in abbrs
    _, abbrs2 = extract_candidates("ahoj jak se mas")
    assert abbrs2 == []


def test_extract_candidates_stoplist_and_limits():
    _, abbrs = extract_candidates("OK AI IT LOL")
    assert abbrs == []
    codes, _ = extract_candidates("470-2110 470-2111 470-2112")
    assert len(codes) == 2  # MAX_SUBJECTS


def test_fact_line_compact_and_marks_discontinued():
    line = _fact_line(
        {
            "code": "470-2110",
            "abbr": "MA1",
            "name": "Matematická analýza 1",
            "department": "470",
            "guarantor": "prof. X",
            "credits_default": 6,
            "discontinued_year": "2024",
            "anotace": "a" * 1000,
            "podminky": "p" * 1000,
        }
    )
    assert "470-2110" in line and "MA1" in line
    assert "zrušený" in line
    assert len(line) < 1200  # truncation holds


def test_extract_person_query_needs_intent():
    from bot.utils.vsb_katalog import extract_person_query

    assert extract_person_query("kde sedí Gajdoš?") == "Gajdoš"
    assert extract_person_query("mail na Krátkého prosím") == "Krátkého"
    assert extract_person_query("máš email na kratkeho?") == "kratkeho"
    # without intent the name is not looked up - otherwise grounding would run on every message
    assert extract_person_query("Gajdoš je dobrej") is None
    assert extract_person_query("kde sedí?") is None


def test_office_intent_regexes():
    from bot.utils.vsb_katalog import _RE_FACULTY, _RE_OFFICE_INTENT

    assert _RE_OFFICE_INTENT.search("kdy má otevřeno studijko na FEI")
    assert _RE_OFFICE_INTENT.search("studijní oddělení EKF hodiny")
    assert not _RE_OFFICE_INTENT.search("kdy je zkouška")
    assert _RE_FACULTY.search("na fei").group(1).upper() == "FEI"
