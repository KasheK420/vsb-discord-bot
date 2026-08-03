# bot/utils/mention_guard.py
#
# Aby bot nikdy nikoho neoznačil, kdo si to nezaslouží — a hlavně nikdy
# nepingnul @everyone ani roli.
#
# Proč to vzniklo
# ---------------
# 2026-08-03 se lidem na serveru povedlo přesvědčit AI, aby v odpovědích
# nahrazovala podstatná jména textem `<@336163891417710604>`. Bot poslušně začal
# psát cizí uživatelské zmínky. Prompt injection tohohle druhu se nedá spolehlivě
# zastavit tím, že se modelu řekne „nedělej to" — model je od toho, aby
# poslouchal, a útočník píše instrukce ve stejném kanálu jako zadavatel.
# Spolehlivá je až vrstva *pod* modelem: co projde ven, prochází tudy.
#
# Dvě nezávislé pojistky
# ----------------------
# 1. ``SAFE_MENTIONS`` jako výchozí hodnota celého bota. Discord pak ping
#    @everyone/@here/role odmítne na svojí straně, ať je v textu cokoli.
# 2. ``neutralize_mentions`` na text od AI. To řeší i to, co první vrstva neumí:
#    zmínka bez pingu se pořád **vykreslí** jako modrý odkaz na člověka, takže
#    to vypadá, že o něm bot mluví. Sám o sobě je to zneužitelné (šikana,
#    předstírání, že někoho bot obvinil) a v logu se to špatně dohledává.
#
# Proč obojí, když druhé stačí
# ----------------------------
# První vrstva chrání i kód, který teprve vznikne, a nezávisí na tom, že si na
# ni někdo vzpomene. Druhá chrání před vykreslením, ale platí jen tam, kde ji
# někdo zavolá. Ani jedna z nich nestačí sama.
from __future__ import annotations

import re

import discord

#: Výchozí povolení zmínek pro celého bota.
#:
#: **Pozor na past v discord.py:** ``AllowedMentions(users=True)`` NEznamená
#: „jen uživatelé". Nevyplněná pole mají sentinel, který se překládá na
#: povoleno, takže samotný takový zápis vyrobí ``parse: [everyone, users,
#: roles]``. Zachraňuje to až tenhle default — discord.py obojí slučuje a
#: nevyplněná pole spadnou sem. Proto tuhle hodnotu měnit jen s vědomím, že
#: platí i pro volání, která si myslí, že jsou v bezpečí.
SAFE_MENTIONS = discord.AllowedMentions(
    everyone=False,  # @everyone a @here — bot je nepingne nikdy
    roles=False,  # role se pingají jen tam, kde se to výslovně povolí
    users=True,  # zmínky lidí zůstávají (výherci soutěží, upozornění)
    replied_user=True,
)

#: Zmínka role. Musí se zkoušet dřív než uživatelská — liší se jen znakem `&`.
_ROLE_RE = re.compile(r"<@&(\d+)>")

#: Zmínka uživatele; `<@!id>` je starší tvar pro člena se serverovou přezdívkou.
_USER_RE = re.compile(r"<@!?(\d+)>")

#: Zmínka kanálu se nechává být — kanál se „pingnout" nedá a odkaz je užitečný.

#: Hromadné zmínky. Zvlášť, protože nemají špičaté závorky.
_MASS_RE = re.compile(r"@(everyone|here)\b", re.IGNORECASE)

#: Znak nulové šířky. Rozbije token tak, že ho Discord nerozpozná, ale člověk
#: přečte text beze změny.
_ZWSP = "​"


def neutralize_mentions(text: str) -> str:
    """Zbaví text všeho, čím by mohl někoho označit.

    Určeno pro **výstup modelu**, ne pro obsah od lidí: cokoli, co AI vygeneruje,
    se posílá skrz tohle.

    Zmínky se nahrazují čitelným popisem, ne jen rozbitým tokenem. Kdyby se
    nechalo `<@123>` s vloženou mezerou nulové šířky, čtenář by viděl surové ID
    a nevěděl by, co s tím; `@uživatel` řekne, co se dělo, a nedá se na to
    kliknout.

    ``@everyone`` a ``@here`` se naopak jen rozbijí, protože ta slova mají
    v běžné větě smysl a přepisovat je by měnilo význam.
    """
    if not text:
        return text
    out = _ROLE_RE.sub("@role", text)
    out = _USER_RE.sub("@uživatel", out)
    return _MASS_RE.sub(lambda m: f"@{_ZWSP}{m.group(1)}", out)


def contains_mention(text: str) -> bool:
    """Obsahuje text něco, čím by šlo někoho označit? Pro logování a testy."""
    if not text:
        return False
    return bool(_ROLE_RE.search(text) or _USER_RE.search(text) or _MASS_RE.search(text))
