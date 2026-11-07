# bot/utils/log_panels.py
#
# Layout of the persistent panels in the admin channel. Pure functions — no network,
# no database, no Discord apart from building the embed, so they can be tested.
#
# Why panels instead of a message stream
# --------------------------------------
# Until 2026-08-04 the admin channel received ~1,670 messages a day and 93% of them
# were two categories: member changes and intermediate login steps. Nobody read it
# because it could not be read. A panel does the opposite: **one message that is
# rewritten in place** and shows state, not history. History is on the web, where
# it can be searched.
#
# Two panels, each with a different lifecycle:
#
#   overview — persistent, message ID in the database. A restart must not duplicate
#              it, otherwise dead panels would pile up in the channel after every
#              deploy (Watchtower does several a day).
#   run      — one per bot start. Here a new message after a restart is desirable:
#              it is a record that "this run started here" and the old one stays
#              above it.
from __future__ import annotations

from datetime import UTC, datetime

import discord

#: Panel keys. The string is also the primary key in `log_panels`.
PANEL_PREHLED = "prehled"
PANEL_BEH = "beh"


def formatuj_dobu(sekundy: float) -> str:
    """Human-readable uptime. Days are shown only when there are any."""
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
    """Thousands separated by a space — 1 847 reads better than 1847."""
    if n is None:
        return "—"
    return f"{n:,}".replace(",", " ")


def postav_prehled(data: dict, *, ted: datetime | None = None) -> discord.Embed:
    """The overview panel.

    The fields are deliberately terse and in a fixed order: the eye reads the
    panel by column, not by row, and that only works when the layout never changes.

    A missing value is shown as a dash, not as zero. "Don't know" and "zero" are
    different things, and mixing them up means claiming something we do not know
    — for example when the database happens to be down.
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


#: Fields of the run panel in reading order, with their human-readable names.
#:
#: An allowlist, not a blocklist: anything not in it is not shown. The startup
#: phases fill the dict with dozens of keys (Bot ID, Cached Users, Global Scope,
#: Commands Synced…) and most of them are interesting about once a year while
#: debugging. The panel should say whether the bot came up and what is wrong — the
#: rest is in the application log.
BEH_POLE = (
    ("rozsireni", "Rozšíření"),
    ("konfigurace", "Konfigurace"),
    ("sluzby", "Služby"),
    ("Startup Time", "Náběh"),
    ("posledni chyba", "⚠️ Chyba"),
    ("posledni_chyba", "⚠️ Chyba"),
)


def postav_beh(data: dict) -> discord.Embed:
    """The panel for one bot run.

    Replaces three embeds that startup dumped into the channel: its own status
    embed with twenty fields, a config verification listing with every channel
    and role, and (briefly) a third panel I added by mistake.

    Listing ten channels that are fine is pointless — they are supposed to be
    fine. What is interesting is what is missing, and that fits on one line.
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


#: Public status panel in the information channel.
PANEL_VEREJNY = "verejny_stav"


def postav_verejny_stav(data: dict, *, ted: datetime | None = None) -> discord.Embed:
    """The "how is the server doing" panel for members.

    A different audience than the admin panel, hence different content. Error
    counts, missing configuration and internal IDs do not belong here — they tell
    a member nothing and make things look worse than they are.

    At the same time it should not be just a traffic light. Nobody comes back to
    read four green dots a second time; server numbers they do, and the service
    status rides along. When something goes down, the panel says so at the top
    and with its color.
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
