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


#: Pole panelu běhu v pořadí, v jakém se mají číst, a jak se jmenují lidsky.
#:
#: Bílá listina, ne černá: co v ní není, se neukáže. Startovní fáze plní slovník
#: desítkami klíčů (Bot ID, Cached Users, Global Scope, Commands Synced…) a
#: většina z nich je zajímavá tak jednou za rok při ladění. Panel má říct, jestli
#: bot naskočil a co nesedí — zbytek je v aplikačním logu.
BEH_POLE = (
    ("rozsireni", "Rozšíření"),
    ("konfigurace", "Konfigurace"),
    ("sluzby", "Služby"),
    ("Startup Time", "Náběh"),
    ("posledni chyba", "⚠️ Chyba"),
    ("posledni_chyba", "⚠️ Chyba"),
)


def postav_beh(data: dict) -> discord.Embed:
    """Panel jednoho běhu bota.

    Nahrazuje tři embedy, které start vysypal do kanálu: vlastní stavový embed
    s dvaceti poli, výpis ověření konfigurace se všemi kanály a rolemi, a
    (krátce) třetí panel, který jsem omylem přidal navíc.

    Vypisovat deset kanálů, které jsou v pořádku, nemá cenu — v pořádku být
    mají. Zajímavé je, co chybí, a to se vejde na řádek.
    """
    chyba = data.get("posledni chyba") or data.get("posledni_chyba")
    faze = str(data.get("Phase") or data.get("faze") or "")
    hotovo = "ready" in faze.lower() or "načtena" in faze.lower()

    barva = (
        discord.Color.orange()
        if chyba
        else (discord.Color.green() if hotovo else discord.Color.blurple())
    )
    embed = discord.Embed(title="🚀  Běh bota", color=barva)

    start = data.get("start")
    casti = [f"spuštěn {discord.utils.format_dt(start, 'R')}"] if start else []
    if faze:
        casti.append(f"fáze: **{faze}**")
    embed.description = " · ".join(casti) if casti else "startuje"

    videno = set()
    for klic, popisek in BEH_POLE:
        hodnota = data.get(klic)
        if not hodnota or popisek in videno:
            continue
        videno.add(popisek)
        embed.add_field(name=popisek, value=str(hodnota)[:400], inline=False)

    embed.set_footer(text="Jeden panel na spuštění • aktualizuje se během startu")
    return embed


#: Veřejný panel stavu v informační místnosti.
PANEL_VEREJNY = "verejny_stav"


def postav_verejny_stav(data: dict, *, ted: datetime | None = None) -> discord.Embed:
    """Panel „jak na tom server je" pro členy.

    Jiné publikum než admin panel, tedy jiný obsah. Počty chyb, chybějící
    konfigurace ani interní ID sem nepatří — nic členovi neřeknou a vypadá to
    hůř, než jak se to má.

    Zároveň to nemá být jen semafor. Čtyři zelené tečky si nikdo nepřijde
    přečíst podruhé; čísla o serveru ano, a stav služeb se u nich sveze. Když
    něco spadne, panel to řekne nahoře a barvou.
    """
    ted = ted or datetime.now(UTC)
    sluzby = data.get("sluzby") or {}
    vse_ok = all(sluzby.values()) if sluzby else True

    embed = discord.Embed(
        title="VŠB-TUO Discord",
        color=discord.Color.green() if vse_ok else discord.Color.orange(),
        description=(
            "🟢 **Všechno běží**"
            if vse_ok
            else (
                "🟠 **Něco zrovna nefunguje.** Pracujeme na tom — pokud se ti "
                "nedaří ověřit, zkus to prosím za chvíli."
            )
        ),
    )

    clenu = data.get("clenu")
    overenych = data.get("overenych")
    podil = ""
    if clenu and overenych:
        podil = f"  ·  {round(overenych / clenu * 100)} %"

    embed.add_field(name="👥  Členů", value=f"**{_cislo(clenu)}**", inline=True)
    embed.add_field(name="🎓  Ověřených", value=f"**{_cislo(overenych)}**{podil}", inline=True)
    embed.add_field(
        name="🟣  Aktivních dnes", value=f"**{_cislo(data.get('aktivnich_dnes'))}**", inline=True
    )

    ve_voice = data.get("ve_voice")
    if ve_voice is not None:
        embed.add_field(name="🔊  Ve voice", value=f"**{_cislo(ve_voice)}**", inline=True)
    if data.get("zprav_celkem"):
        embed.add_field(
            name="💬  Zpráv celkem", value=f"**{_cislo(data['zprav_celkem'])}**", inline=True
        )
    uptime = data.get("uptime_s")
    if uptime is not None:
        embed.add_field(name="⏱️  Bot běží", value=f"**{formatuj_dobu(uptime)}**", inline=True)

    popisky = {"overovani": "Ověřování", "web": "Web", "ai": "AI asistent", "bot": "Bot"}
    radky = [f"{'🟢' if sluzby[k] else '🔴'} {p}" for k, p in popisky.items() if k in sluzby]
    if radky:
        embed.add_field(name="Stav služeb", value="  ·  ".join(radky), inline=False)

    if data.get("ikona"):
        embed.set_thumbnail(url=data["ikona"])
    embed.set_footer(text="vsb-discord.cz  ·  aktualizuje se každých pár minut")
    embed.timestamp = ted
    return embed
