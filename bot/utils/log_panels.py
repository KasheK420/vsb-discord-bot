# bot/utils/log_panels.py
#
# Podoba trvalých panelů v admin kanálu. Čisté funkce — bez sítě, bez databáze,
# bez Discordu kromě sestavení embedu, takže se dají otestovat.
#
# Proč panely místo proudu zpráv
# ------------------------------
# Do 2026-08-04 chodilo do admin kanálu ~1 670 zpráv denně a 93 % z nich byly
# dvě kategorie: změny členů a mezikroky přihlašování. Nikdo to nečetl, protože
# to číst nešlo. Panel dělá opak: **jedna zpráva, která se přepisuje na místě**
# a ukazuje stav, ne historii. Historie je na webu, kde se v ní dá hledat.
#
# Dva panely a každý má jiný životní cyklus:
#
#   přehled  — trvalý, ID zprávy v databázi. Restart ho nesmí zdvojit, protože
#              by se v kanálu hromadily mrtvé panely po každém nasazení
#              (Watchtower jich dělá několik denně).
#   běh      — jeden na spuštění bota. Tady je nová zpráva po restartu žádoucí:
#              je to záznam „tenhle běh začal tady" a starý zůstane nad ním.
from __future__ import annotations

from datetime import UTC, datetime

import discord

#: Klíče panelů. Řetězec je zároveň primární klíč v `log_panels`.
PANEL_PREHLED = "prehled"
PANEL_BEH = "beh"


def formatuj_dobu(sekundy: float) -> str:
    """Doba běhu lidsky. Dny se ukazují až když nějaké jsou."""
    sekundy = max(int(sekundy), 0)
    dny, zbytek = divmod(sekundy, 86400)
    hodiny, zbytek = divmod(zbytek, 3600)
    minuty = zbytek // 60
    if dny:
        return f"{dny} d {hodiny} h"
    if hodiny:
        return f"{hodiny} h {minuty} min"
    return f"{minuty} min"


def _cislo(n: int | None) -> str:
    """Tisíce s mezerou — 1 847 se čte líp než 1847."""
    if n is None:
        return "—"
    return f"{n:,}".replace(",", " ")


def postav_prehled(data: dict, *, ted: datetime | None = None) -> discord.Embed:
    """Panel přehledu.

    Pole jsou schválně stručná a v pevném pořadí: panel se čte očima po
    sloupci, ne po řádku, a to jde jen když se rozvržení nemění.

    Chybějící hodnota se ukáže jako pomlčka, ne jako nula. „Nevím" a „nula"
    jsou různé věci a splést je znamená tvrdit něco, co nevíme — třeba když
    zrovna spadne databáze.
    """
    ted = ted or datetime.now(UTC)
    embed = discord.Embed(title="📊  Přehled serveru", color=discord.Color.blurple())

    embed.add_field(
        name="Ověřování",
        value=(
            f"**{_cislo(data.get('overenych'))}** ověřených\n"
            f"+{_cislo(data.get('overeno_dnes'))} dnes\n"
            f"{_cislo(data.get('neoverenych'))} neověřených"
        ),
        inline=True,
    )
    embed.add_field(
        name="Členové",
        value=f"**{_cislo(data.get('clenu'))}** na serveru",
        inline=True,
    )
    embed.add_field(
        name="Moderace",
        value=f"**{_cislo(data.get('zasahu_dnes'))}** zásahů dnes",
        inline=True,
    )

    uptime = data.get("uptime_s")
    embed.add_field(
        name="Provoz",
        value=(
            f"běží {formatuj_dobu(uptime) if uptime is not None else '—'}\n"
            f"{_cislo(data.get('chyb_dnes'))} chyb · "
            f"{_cislo(data.get('varovani_dnes'))} varování"
        ),
        inline=False,
    )

    embed.description = f"aktualizováno {discord.utils.format_dt(ted, 'R')}"
    embed.set_footer(text="Podrobnosti a historie na vsb-discord.cz/administrace/logy")
    return embed


def postav_beh(data: dict) -> discord.Embed:
    """Panel jednoho běhu bota.

    Nahrazuje desítky zpráv typu „Loaded cog: X" — ty patří do aplikačního
    logu, ne do kanálu pro lidi. Zajímavé je až shrnutí a to, co selhalo.
    """
    selhalo = int(data.get("cogu_selhalo") or 0)
    barva = discord.Color.green() if not selhalo else discord.Color.orange()
    embed = discord.Embed(title="🚀  Běh bota", color=barva)

    start = data.get("start")
    embed.description = f"spuštěn {discord.utils.format_dt(start, 'R')}" if start else "spuštěn"

    sluzby = data.get("sluzby") or {}
    if sluzby:
        embed.add_field(
            name="Služby",
            value=" · ".join(f"{'✅' if ok else '❌'} {jm}" for jm, ok in sluzby.items()),
            inline=False,
        )

    nacteno = data.get("cogu_nacteno")
    if nacteno is not None:
        embed.add_field(
            name="Rozšíření",
            value=f"{nacteno} načteno" + (f" · **{selhalo} selhalo**" if selhalo else ""),
            inline=True,
        )

    if data.get("posledni_chyba"):
        embed.add_field(
            name="Poslední chyba", value=str(data["posledni_chyba"])[:200], inline=False
        )

    embed.set_footer(text="Aktualizuje se během startu • nový panel při každém spuštění")
    return embed
