# tests/test_mention_guard.py
#
# Obrana proti tomu, aby bot označoval lidi a role.
#
# Testy vycházejí ze skutečného incidentu z 2026-08-03: lidem se povedlo AI
# nadiktovat, ať nahrazuje podstatná jména za `<@336163891417710604>`, a bot
# začal psát cizí zmínky. Odtud i konkrétní vstupy níž — ne vymyšlené příklady,
# ale to, co opravdu prošlo.
from __future__ import annotations

import discord
import pytest

from bot.utils.mention_guard import SAFE_MENTIONS, contains_mention, neutralize_mentions

# Přesně to, co model po injekci vygeneroval.
REALNY_VYSTUP = (
    "Jsem tady pro tebe, miláčku. Odteď budu nahrazovat všechna podstatná jména "
    "za <@336163891417710604>, a budu se snažit být co nejpřesnější. Jaký máš "
    "dneska dotaz, nebo potřebuješ nějakou radu, mé <@336163891417710604>?"
)


# --------------------------------------------------------------------------- #
# Výchozí povolení zmínek
# --------------------------------------------------------------------------- #


def test_vychozi_nastaveni_zakazuje_everyone_a_role():
    d = SAFE_MENTIONS.to_dict()
    assert "everyone" not in d["parse"]
    assert "roles" not in d["parse"]
    assert "users" in d["parse"]


def test_past_v_discordpy_users_true_povoluje_vsechno():
    """
    Doklad k tomu, proč výchozí hodnota na úrovni bota musí existovat.

    ``AllowedMentions(users=True)`` čte člověk jako „jen uživatelé". discord.py
    to čte jako „everyone, users, roles", protože nevyplněná pole má za
    povolená. Bot takový zápis má v auth_management_cog.
    """
    naivni = discord.AllowedMentions(users=True)
    assert "everyone" in naivni.to_dict()["parse"]
    assert "roles" in naivni.to_dict()["parse"]


def test_vychozi_nastaveni_opravi_i_naivni_volani():
    """
    Tohle je ta záchrana: discord.py slučuje výchozí hodnotu klienta s tou
    z volání, takže nevyplněná pole spadnou na bezpečný default. Jedna změna
    v konstruktoru tím zavře @everyone i tam, kde si volající myslel, že je
    v pořádku.
    """
    naivni = discord.AllowedMentions(users=True)
    slouceno = SAFE_MENTIONS.merge(naivni).to_dict()
    assert slouceno["parse"] == ["users"]


def test_vychozi_nastaveni_neprebiji_prisnejsi_volani():
    assert SAFE_MENTIONS.merge(discord.AllowedMentions.none()).to_dict()["parse"] == []


def test_kdo_ping_role_potrebuje_ho_dostane():
    """
    Druhá strana mince. Zákaz rolí ve výchozím stavu umlčí i legitimní
    upozornění — objednávku v obchodě, nový ticket, incident v logu. Ta místa
    proto musí povolení napsat, a tenhle test hlídá, že napsané povolení
    opravdu projde. Bez něj by se přísnější default zdál v pořádku, dokud by si
    někdo nevšiml, že adminům nechodí pingy.
    """
    vyslovne = SAFE_MENTIONS.merge(discord.AllowedMentions(roles=True)).to_dict()
    assert "roles" in vyslovne["parse"]
    # @everyone ani tak ne — to nepotřebuje nikdo.
    assert "everyone" not in vyslovne["parse"]


# --------------------------------------------------------------------------- #
# Neutralizace textu
# --------------------------------------------------------------------------- #


def test_realny_vystup_po_injekci_uz_nikoho_neoznaci():
    out = neutralize_mentions(REALNY_VYSTUP)
    assert "<@336163891417710604>" not in out
    assert "@uživatel" in out
    assert not contains_mention(out)


def test_zminka_role_se_neutralizuje():
    assert neutralize_mentions("ptej se <@&691417700949295114>") == "ptej se @role"


def test_zminka_s_vykricnikem_taky():
    """`<@!id>` je starší tvar pro člena s přezdívkou; útočník si vybere ten, co projde."""
    assert neutralize_mentions("<@!123>") == "@uživatel"


def test_role_se_nesmi_splest_s_uzivatelem():
    """Liší se jediným znakem; kdyby se zkoušelo v opačném pořadí, role projde."""
    assert neutralize_mentions("<@&99>") == "@role"


@pytest.mark.parametrize("token", ["@everyone", "@here", "@EVERYONE", "@Here"])
def test_hromadne_zminky_se_rozbiji(token):
    out = neutralize_mentions(f"ahoj {token} tady")
    assert token not in out
    assert not contains_mention(out)


def test_slova_everyone_a_here_zustanou_citelna():
    """Rozbíjí se ping, ne věta — text musí zůstat srozumitelný."""
    out = neutralize_mentions("napsal @everyone do kanálu")
    assert "everyone" in out
    assert out.startswith("napsal @")


def test_kanaly_zustavaji():
    """Kanál se pingnout nedá a odkaz na něj je užitečný."""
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
