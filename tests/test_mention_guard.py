# tests/test_mention_guard.py
#
# Defense against the bot mentioning people and roles.
#
# The tests are based on a real incident from 2026-08-03: people managed to tell
# the AI to replace nouns with `<@336163891417710604>`, and the bot started writing
# mentions of other people. Hence the concrete inputs below - not made-up
# examples, but what actually got through.
from __future__ import annotations

import discord
import pytest

from bot.utils.mention_guard import SAFE_MENTIONS, contains_mention, neutralize_mentions

# Exactly what the model generated after the injection.
REALNY_VYSTUP = (
    "Jsem tady pro tebe, miláčku. Odteď budu nahrazovat všechna podstatná jména "
    "za <@336163891417710604>, a budu se snažit být co nejpřesnější. Jaký máš "
    "dneska dotaz, nebo potřebuješ nějakou radu, mé <@336163891417710604>?"
)


# --------------------------------------------------------------------------- #
# Default allowed mentions
# --------------------------------------------------------------------------- #


def test_vychozi_nastaveni_zakazuje_everyone_a_role():
    d = SAFE_MENTIONS.to_dict()
    assert "everyone" not in d["parse"]
    assert "roles" not in d["parse"]
    assert "users" in d["parse"]


def test_past_v_discordpy_users_true_povoluje_vsechno():
    """
    Evidence for why a bot-level default must exist.

    A human reads ``AllowedMentions(users=True)`` as "users only". discord.py
    reads it as "everyone, users, roles", because it treats unset fields as
    allowed. The bot has such a call in auth_management_cog.
    """
    naivni = discord.AllowedMentions(users=True)
    assert "everyone" in naivni.to_dict()["parse"]
    assert "roles" in naivni.to_dict()["parse"]


def test_vychozi_nastaveni_opravi_i_naivni_volani():
    """
    This is the rescue: discord.py merges the client default with the one from
    the call, so unset fields fall back to the safe default. One change in the
    constructor thereby shuts @everyone even where the caller thought it was
    fine.
    """
    naivni = discord.AllowedMentions(users=True)
    slouceno = SAFE_MENTIONS.merge(naivni).to_dict()
    assert slouceno["parse"] == ["users"]


def test_vychozi_nastaveni_neprebiji_prisnejsi_volani():
    assert SAFE_MENTIONS.merge(discord.AllowedMentions.none()).to_dict()["parse"] == []


def test_kdo_ping_role_potrebuje_ho_dostane():
    """
    The other side of the coin. Banning roles by default also silences
    legitimate alerts - a shop order, a new ticket, an incident in the log. Those
    places must therefore spell out the permission, and this test ensures that an
    explicit permission really goes through. Without it the stricter default
    would seem fine until someone noticed that admins are not getting pings.
    """
    vyslovne = SAFE_MENTIONS.merge(discord.AllowedMentions(roles=True)).to_dict()
    assert "roles" in vyslovne["parse"]
    # Still no @everyone - nobody needs that.
    assert "everyone" not in vyslovne["parse"]


# --------------------------------------------------------------------------- #
# Text neutralization
# --------------------------------------------------------------------------- #


def test_realny_vystup_po_injekci_uz_nikoho_neoznaci():
    out = neutralize_mentions(REALNY_VYSTUP)
    assert "<@336163891417710604>" not in out
    assert "@uživatel" in out
    assert not contains_mention(out)


def test_zminka_role_se_neutralizuje():
    assert neutralize_mentions("ptej se <@&691417700949295114>") == "ptej se @role"


def test_zminka_s_vykricnikem_taky():
    """`<@!id>` is the older nickname-member form; an attacker picks whichever passes."""
    assert neutralize_mentions("<@!123>") == "@uživatel"


def test_role_se_nesmi_splest_s_uzivatelem():
    """They differ by one character; checked in the opposite order, the role gets through."""
    assert neutralize_mentions("<@&99>") == "@role"


@pytest.mark.parametrize("token", ["@everyone", "@here", "@EVERYONE", "@Here"])
def test_hromadne_zminky_se_rozbiji(token):
    out = neutralize_mentions(f"ahoj {token} tady")
    assert token not in out
    assert not contains_mention(out)


def test_slova_everyone_a_here_zustanou_citelna():
    """The ping is broken, not the sentence - the text must stay readable."""
    out = neutralize_mentions("napsal @everyone do kanálu")
    assert "everyone" in out
    assert out.startswith("napsal @")


def test_kanaly_zustavaji():
    """A channel cannot be pinged and a link to it is useful."""
    assert neutralize_mentions("mrkni do <#691407527253901312>") == (
        "mrkni do <#691407527253901312>"
    )


def test_bezny_text_se_nemeni():
    text = "Ahoj, dneska je hezky. Cena je 100 Kč, e-mail neuvádím."
    assert neutralize_mentions(text) == text


def test_prazdny_vstup():
    assert neutralize_mentions("") == ""
    assert neutralize_mentions(None) is None


def test_vice_zminek_najednou():
    out = neutralize_mentions("<@1> <@&2> @everyone <@!3>")
    assert not contains_mention(out)
    assert out.count("@uživatel") == 2
    assert out.count("@role") == 1


def test_contains_mention_pozna_vsechny_tvary():
    assert contains_mention("<@1>")
    assert contains_mention("<@!1>")
    assert contains_mention("<@&1>")
    assert contains_mention("@everyone")
    assert contains_mention("@here")
    assert not contains_mention("běžná věta bez zmínek")
    assert not contains_mention("<#123>")
    assert not contains_mention("")
