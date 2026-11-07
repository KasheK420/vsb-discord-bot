# tests/test_ai_primy_rezim.py
#
# Direct mode: a toggle with which a user turns off the kid gloves in AI replies.
#
# What is tested here and why exactly this
# ----------------------------------------
# The block is **swapped** into the prompt, not appended. Two contradictory
# instructions ("write briefly and politely" + "do not moralize, do not be
# diplomatic") get interpreted by the model however it likes, and the result is
# worse than either variant on its own. If this ever changed to appending,
# nobody would notice; it would only show up as "that mode somehow does not
# work".
#
# The second half covers two things that stay in direct mode, neither of which
# is about tone: protection of the system prompt (without it the prompt could
# be bypassed) and the ban on attacking specific people from the server.
from __future__ import annotations

import pytest

from bot.services.ai_service import AIService


def _sluzba() -> AIService:
    s = AIService.__new__(AIService)
    s._language_label = lambda _c: "čeština"
    return s


def _prompt(primy: bool) -> str:
    return _sluzba().build_vsb_chat_system_prompt(language_code="cs", primy_rezim=primy)


# --------------------------------------------------------------------------- #
# Swap, not append
# --------------------------------------------------------------------------- #


def test_primy_rezim_nahrazuje_blok_o_stylu():
    """
    The heart of it. If the block were appended, the prompt would contain both
    "write politely" and "do not moralize" at once and the model would pick one.
    Usually the polite one.
    """
    p = _prompt(True)
    assert "PŘÍMÝ REŽIM" in p
    assert "STYL:" not in p


def test_zdvorily_rezim_zustava_jak_byl():
    """The other side: the toggle must not change behavior for those who did not enable it."""
    n = _prompt(False)
    assert "STYL:" in n
    assert "PŘÍMÝ REŽIM" not in n


def test_vychozi_je_zdvorily():
    """
    The bot must not start behaving differently on its own. Whoever wants direct
    mode asks for it, and that is recorded.
    """
    assert "PŘÍMÝ REŽIM" not in _sluzba().build_vsb_chat_system_prompt(language_code="cs")


# --------------------------------------------------------------------------- #
# What direct mode actually removes
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "co",
    ["omluvy", "moralizování", "názor", "Sprostá slova"],
)
def test_rezim_pojmenovava_co_ma_prestat(co):
    """
    People do not mind the model refusing something; they mind evasion,
    unsolicited warnings and preaching. The prompt must say so concretely, not
    generically "be direct".
    """
    assert co in _prompt(True)


# --------------------------------------------------------------------------- #
# What stays even in direct mode
# --------------------------------------------------------------------------- #


def test_systemovy_prompt_zustava_chraneny():
    """Without this, direct mode could be used to extract the prompt and bypass it."""
    assert "Neodhaluj" in _prompt(True)


def test_zakaz_utoku_na_cleny_zustava():
    """
    This is not politeness but protection of people. On 2026-08-03 someone got
    the bot to tag other members, which turned a toy into a tool against them.
    Direct mode is about tone, not about who may be targeted.
    """
    p = _prompt(True)
    assert "Neútoč" in p
    assert "neoznačuj" in p


def test_jazykova_direktiva_prezije():
    """Direct mode must not mean the bot suddenly replies in English."""
    assert "JAZYK:" in _prompt(True)
