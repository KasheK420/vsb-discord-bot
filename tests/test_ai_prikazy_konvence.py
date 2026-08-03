"""
Konvence pojmenování příkazů: jména anglicky, popisy česky.

Změřeno na repu 2026-08-03:

    jména příkazů:   172 anglicky, 1 česky  (`pamet` — jediná výjimka)
    popisy příkazů:   41 anglicky, 132 česky

Konvence tedy je: **jméno je identifikátor, popis je text pro člověka.**
`/warn` → „Varovat uživatele", `/ban` → „Zabanovat uživatele". Jediné české
jméno bylo `pamet`, přejmenováno na `memory`.

Test hlídá jména, ne popisy — u popisů je čeština správně a záměrně.
"""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DIAKRITIKA = set("áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ")


def _vsechna_jmena() -> list[str]:
    import importlib
    import pkgutil

    import bot.cogs

    jmena: list[str] = []
    for modinfo in pkgutil.iter_modules(bot.cogs.__path__):
        try:
            mod = importlib.import_module(f"bot.cogs.{modinfo.name}")
        except Exception:
            continue
        for obj in vars(mod).values():
            if not isinstance(obj, type):
                continue
            for atr in vars(obj).values():
                prikazy = getattr(atr, "commands", None)
                if prikazy:
                    jmena.extend(c.name for c in prikazy)
                elif getattr(atr, "name", None) and hasattr(atr, "callback"):
                    jmena.append(atr.name)
    return jmena


def test_zadne_jmeno_prikazu_nema_diakritiku():
    """Jméno příkazu je identifikátor — píše ho člověk do Discordu a musí
    fungovat i bez české klávesnice."""
    spatna = [j for j in _vsechna_jmena() if set(j) & DIAKRITIKA]
    assert not spatna, f"příkazy s diakritikou v názvu: {spatna}"


@pytest.mark.parametrize("ceske", ["pamet", "zpravy", "overeni", "prikazy", "uzivatele"])
def test_ceska_jmena_bez_diakritiky_se_nepouzivaji_v_ai(ceske):
    """Regrese na `/ai pamet`: čeština bez diakritiky projde testem výš,
    ale je to pořád české slovo mezi 172 anglickými."""
    import bot.cogs.ai as ai_mod

    jmena = {c.name for c in ai_mod.AICog.ai.commands}
    assert ceske not in jmena, f"/ai {ceske} vybočuje z anglických názvů"


def test_admin_prikaz_na_pamet_existuje_a_je_chraneny():
    """Náhled do cizí paměti smí jen admin — a musí to hlídat dekorátor,
    ne jen `default_permissions` (to je pouze viditelnost)."""
    import bot.cogs.ai as ai_mod

    prikaz = next(c for c in ai_mod.AICog.ai.commands if c.name == "memory_of")
    kontroly = getattr(prikaz, "checks", [])
    assert kontroly, "/ai memory_of nemá žádnou runtime kontrolu oprávnění"
