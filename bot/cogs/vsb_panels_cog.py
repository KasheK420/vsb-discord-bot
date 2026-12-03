"""
bot/cogs/vsb_panels_cog.py

The VSB server's standing panels: role pickers, the info board and the rules.
Replaces the old "Vratny" bot, which went down on 2026-07-19 and left behind
eight role panels whose buttons still render but no longer do anything.

Why this does not reuse self_roles_cog
--------------------------------------
That cog is a generic builder: an admin assembles a menu at runtime and it is
stored in the DB keyed by message_id. These panels are the opposite — the
seven faculties are a constant, not a runtime decision. Declaring them in code
means a custom_id can be ``vsb:<panel>:<row>`` with NO message id in it, so:

  * the view is persistent without a single DB row,
  * a panel can be deleted and reposted without breaking its buttons,
  * several select menus can share one message, because we build the View.

Extending self_roles_cog instead would have needed a schema migration and put
already-published menus at risk, for no gain.

Role and emoji ids below were recovered from the old bot's own custom_ids
(format ``[set.role]<channel>_<message>_<idx>{"<role_id>"}``) and verified
against the live guild on 2026-07-26: every emoji exists, no role is managed,
and all sit below the bot's top role.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass

import discord
from discord import Interaction, app_commands
from discord.ext import commands

# Reuse the pure role-diff helpers rather than reimplementing them.
from bot.cogs.self_roles_cog import compute_toggle_diff, is_role_assignable, role_has_admin

logger = logging.getLogger(__name__)

SELECT_PREFIX = "vsb"
BUTTON_PREFIX = "vsbb"

# The old bot. Its account is still a guild member; only the process is gone.
VRATNY_USER_ID = 691388911137587230


# --------------------------------------------------------------------------- #
# Panel definitions
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RoleOption:
    role_id: int
    label: str
    emoji: str | None = None
    description: str | None = None


@dataclass(frozen=True)
class SelectRow:
    """One dropdown inside a panel. ``key`` must be unique within the panel."""

    key: str
    placeholder: str
    options: tuple[RoleOption, ...]
    min_values: int = 0
    max_values: int = 1


@dataclass(frozen=True)
class LinkButton:
    label: str
    url: str
    emoji: str | None = None


@dataclass(frozen=True)
class Panel:
    key: str
    channel_id: int
    title: str
    description: str
    color: discord.Color
    rows: tuple[SelectRow, ...] = ()
    toggles: tuple[RoleOption, ...] = ()
    links: tuple[LinkButton, ...] = ()
    fields: tuple[tuple[str, str], ...] = ()
    footer: str = ""

    @property
    def marker(self) -> str:
        """Footer text used to recognise our own message on republish."""
        return f"vsb-panel:{self.key}"


CH_VOLBA_STUDIA = 888174112361545778
CH_PICK_YOUR_GAME = 761992051922829342
CH_UNLOCK = 895289302420959303
CH_INFORMACE = 754122278203031697
CH_RULES = 707533998305574952
CH_VSB_NOVINKY = 690959697867571250

# Channels the old bot left content in, established by scanning all 81 text
# channels plus a full pass over #logs (Vratny logged every button click with
# its custom_id, which made the log a complete index of its panels).
VRATNY_CHANNELS = (
    CH_VOLBA_STUDIA,
    CH_PICK_YOUR_GAME,
    CH_UNLOCK,
    CH_INFORMACE,
    CH_RULES,
    CH_VSB_NOVINKY,
)

# Written before the cleanup deletes anything.
#
# MUST live under /app/logs - that is the ONLY host bind mount
# in the production compose file. An earlier version of this pointed at
# /app/var/log, which is the container's writable layer: the backup looked like
# it had been written, and was destroyed by the next `docker compose up -d`.
# A backup on ephemeral storage is worse than none, because it is trusted.
VRATNY_BACKUP_PATH = os.getenv("VRATNY_BACKUP_PATH", "/app/logs/vratny_backup.json")


STUDY_PANEL = Panel(
    key="studium",
    channel_id=CH_VOLBA_STUDIA,
    title="🎓  Nastavení studia",
    description=(
        "Vyber si fakultu, ročník a formu studia. Role usnadňují komunikaci — "
        "díky nim víš, s kým mluvíš, a najdeš spolužáky ze svého oboru.\n\n"
        "*Pick your faculty, year and study form.*\n\n"
        "V každé nabídce platí **jedna volba** — nová automaticky nahradí starou. "
        "Odznačením všeho roli zrušíš."
    ),
    color=discord.Color.from_rgb(0, 91, 170),
    rows=(
        SelectRow(
            key="fakulta",
            placeholder="🏛️  Vyber fakultu…",
            max_values=1,
            options=(
                RoleOption(
                    787052684821528636, "EKF", "<:ekf:888178929691660298>", "Ekonomická fakulta"
                ),
                RoleOption(
                    787052805760221184, "FAST", "<:fast:888178929649713243>", "Fakulta stavební"
                ),
                RoleOption(
                    787052807278166056,
                    "FBI",
                    "<:fbi:888178929649725441>",
                    "Fakulta bezpečnostního inženýrství",
                ),
                RoleOption(
                    787052685651738624,
                    "FEI",
                    "<:fei:888178929624576030>",
                    "Fakulta elektrotechniky a informatiky",
                ),
                RoleOption(787052682858856500, "FS", "<:fs:888178929733632010>", "Fakulta strojní"),
                RoleOption(
                    787052679695433770,
                    "FMT",
                    "<:fmt:888178929674878977>",
                    "Fakulta materiálově-technologická",
                ),
                RoleOption(
                    787052675963420733,
                    "HGF",
                    "<:hgf:888178929855250502>",
                    "Hornicko-geologická fakulta",
                ),
            ),
        ),
        SelectRow(
            key="rocnik",
            # The old panel had five buttons labelled "1. Ročník", "2. Ročník",
            # "3. Ročník", "1. Ročník", "2. Ročník" — bachelor and master were
            # distinguishable only by the emoji colour. Spell out the degree.
            placeholder="🔢  Vyber ročník…",
            max_values=1,
            options=(
                RoleOption(
                    689898671365554288,
                    "Bc. — 1. ročník",
                    "<:6534oneorange:888195668362018866>",
                    "Bakalářské studium",
                ),
                RoleOption(
                    689898703577940103,
                    "Bc. — 2. ročník",
                    "<:9045twoorange:888195668055818291>",
                    "Bakalářské studium",
                ),
                RoleOption(
                    689898753565655105,
                    "Bc. — 3. ročník",
                    "<:1792threeorange:888195668060033025>",
                    "Bakalářské studium",
                ),
                RoleOption(
                    690223264802275484,
                    "NMgr. — 1. ročník",
                    "<:1981fourorange:888195668252958800>",
                    "Navazující magisterské",
                ),
                RoleOption(
                    690223064276926544,
                    "NMgr. — 2. ročník",
                    "<:2427fiveorange:888195668496252928>",
                    "Navazující magisterské",
                ),
            ),
        ),
        SelectRow(
            key="forma",
            placeholder="📅  Vyber formu studia…",
            max_values=1,
            options=(
                RoleOption(690299562782359894, "Prezenční", "🇵", "Denní studium"),
                RoleOption(690299520252117022, "Kombinované", "🇰", "Dálkové studium"),
            ),
        ),
    ),
    footer="Role si můžeš kdykoli změnit",
)


GAMES_PANEL = Panel(
    key="hry",
    channel_id=CH_PICK_YOUR_GAME,
    title="🎮  Herní role",
    description=(
        "Vyber si hry, které hraješ. Získáš přístup k herním místnostem "
        "a ostatní tě najdou, když budou shánět tým.\n\n"
        "*Pick the games you play — you can choose as many as you like.*\n\n"
        "Tady platí **výběr více rolí** naráz. Odznačením roli zase ztratíš."
    ),
    color=discord.Color.from_rgb(88, 101, 242),
    rows=(
        SelectRow(
            key="fps",
            placeholder="🔫  FPS hry…",
            max_values=4,
            options=(
                RoleOption(761994742212853770, "Counter-Strike", "<:csgo:889219226278174730>"),
                RoleOption(889230145615978506, "Valorant", "<:valorant:889219225506443284>"),
                RoleOption(765169855556616213, "Apex Legends", "<:apex:889219225363816448>"),
                RoleOption(765169859616702474, "Rainbow Six", "<:r6:889219225070239846>"),
            ),
        ),
        SelectRow(
            key="moba",
            placeholder="⚔️  MOBA hry…",
            max_values=3,
            options=(
                RoleOption(761994739414597663, "League of Legends", "<:lol:889224418943983737>"),
                RoleOption(889230862607085578, "Dota 2", "<:dota2:889221679379779605>"),
                RoleOption(889230894987087963, "Smite", "<:smite:889225385554894888>"),
            ),
        ),
        SelectRow(
            key="mmo",
            # Guild Wars 2 was dropped: role 889230788246269974 no longer exists,
            # so the old button was broken even while Vratny was alive.
            placeholder="🗡️  MMO hry…",
            max_values=1,
            options=(
                RoleOption(889230772966404127, "World of Warcraft", "<:wowko:889223516040331275>"),
            ),
        ),
        SelectRow(
            key="ostatni",
            placeholder="🕹️  Ostatní hry…",
            max_values=6,
            options=(
                RoleOption(765169857401847819, "Rocket League", "<:rocket:889226169180905503>"),
                RoleOption(889230030742380554, "Minecraft", "<:mc:889223516333932554>"),
                RoleOption(889230503859863602, "Hearthstone", "<:hs:889221446482673746>"),
                RoleOption(889230734613680171, "World of Tanks", "<:wot:889223512726847549>"),
                RoleOption(765169863445446656, "Fall Guys", "<:fg:889226690935521280>"),
                RoleOption(765169861567053835, "GTA V", "<:gtav:889227483801608213>"),
            ),
        ),
    ),
    footer="Vyber si klidně víc her naráz",
)


UNLOCK_PANEL = Panel(
    key="unlock",
    channel_id=CH_UNLOCK,
    title="🔞  Přístup k 18+ obsahu",
    description=(
        "Kliknutím si odemkneš místnosti s obsahem pro dospělé. "
        "Stejným tlačítkem přístup zase zrušíš.\n\n"
        "*Click to unlock the 18+ channels. Click again to lock them back.*\n\n"
        "**Potvrzuješ tím, že ti je 18 let a více.**"
    ),
    color=discord.Color.from_rgb(220, 60, 60),
    toggles=(RoleOption(895558055767457822, "Odemknout 18+", "🔞"),),
    footer="Přepínač — klikni znovu pro zamčení",
)


INFO_PANEL = Panel(
    key="informace",
    channel_id=CH_INFORMACE,
    title="📜  Důležité informace",
    description=(
        "Vítej na studentském Discordu **VŠB-TUO**. " "Než se pustíš do dění, projdi si tohle."
    ),
    color=discord.Color.from_rgb(0, 91, 170),
    fields=(
        (
            "✅  Verifikace",
            "Každý uživatel se musí ověřit přes školní přihlášení (SSO) "
            f"v místnosti <#{691407527253901312}>. Bez ověření zůstaneš jen hostem.",
        ),
        (
            "📘  Pravidla",
            f"Přečti si pravidla v <#{CH_RULES}>. Vstupem na server s nimi souhlasíš.",
        ),
        (
            "🎓  Role",
            f"Nastav si fakultu, ročník a formu studia v <#{CH_VOLBA_STUDIA}>, "
            f"herní role pak v <#{CH_PICK_YOUR_GAME}>. "
            "Díky rolím se studenti snáz najdou mezi sebou.",
        ),
        (
            "❓  Máš dotaz?",
            "Napiš administrátorům nebo moderátorům. "
            "Návrhy na zlepšení serveru patří do místnosti se suggestions.",
        ),
    ),
    footer="Studentská komunita VŠB-TUO",
)


LINKS_PANEL = Panel(
    key="odkazy",
    channel_id=CH_INFORMACE,
    title="🔗  Důležité odkazy",
    description=(
        "Všechno, co student potřebuje, na jednom místě — stačí kliknout.\n\n"
        "*Everything a student needs, one click away.*"
    ),
    color=discord.Color.from_rgb(0, 140, 200),
    # Verified with live HTTP requests on 2026-07-26. Three of the old entries
    # were dropped: the phone directory 404s, e-zdroje.vsb.cz now redirects to an
    # unrelated blog, and the second "rozvrh via Edison" link duplicated Rozvrh.
    # bit.ly shorteners were replaced by the destinations they resolve to.
    links=(
        LinkButton("Mapa VŠB", "https://mapy.vsb.cz/maps/", "🗺️"),
        LinkButton("EDISON", "https://edison.sso.vsb.cz/", "🎓"),
        LinkButton("InNET", "https://innet.vsb.cz/cs/", "🌐"),
        LinkButton("LMS Moodle", "https://lms.vsb.cz/", "📚"),
        LinkButton("Knihovna", "https://knihovna.vsb.cz/cs/", "📖"),
        LinkButton("Rozvrh", "https://rozvrh.vsb.cz/", "🗓️"),
        LinkButton("Menza", "https://stravovani.vsb.cz/webkredit/Ordering/Menu", "🍽️"),
        LinkButton("Pošta (FEI)", "https://posta.vsb.cz/", "✉️"),
        LinkButton("Dobíjení ISIC", "https://eps.vsb.cz/", "💳"),
        LinkButton("Helpdesk", "https://idesk.vsb.cz/", "🛠️"),
    ),
    footer="Odkazy ověřeny 26. 7. 2026",
)


RULES_PANEL = Panel(
    key="pravidla",
    channel_id=CH_RULES,
    title="📘  Pravidla serveru",
    description=(
        "Tento server je studentská komunita **VŠB-TUO**. Primárně slouží Fakultě "
        "elektrotechniky a informatiky, ale role a místnosti máme pro všechny "
        "fakulty. Vítáni jsou i studenti jiných univerzit, středoškoláci, kteří "
        "k nám míří, a absolventi.\n\n"
        "**Vstupem na server souhlasíš s následujícími pravidly.**"
    ),
    color=discord.Color.from_rgb(0, 91, 170),
    fields=(
        (
            "1️⃣  Chovej se slušně",
            "Ke všem s respektem a úctou. Obtěžování, pronásledování, sexismus, "
            "rasismus, pomluvy a šíření nenávisti se netolerují.",
        ),
        (
            "2️⃣  Nespamuj",
            "Sebepropagace, pozvánky na jiné servery a reklama jen s výslovným "
            "svolením správce nebo moderátora. Platí i pro soukromé zprávy členům.",
        ),
        (
            "3️⃣  Žádný NSFW obsah mimo vyhrazené místnosti",
            "Texty, obrázky i odkazy směřující na nahotu, sex, násilí nebo jiný "
            "znepokojivý obsah patří výhradně do označených místností.",
        ),
        (
            "4️⃣  Nahlas problémy",
            "Když uvidíš cokoli, co porušuje pravidla nebo ohrožuje tvou "
            "bezpečnost, řekni to správci či moderátorovi.",
        ),
        (
            "5️⃣  Neslouží k podvádění",
            "Pomáhejte si, raďte a předávejte informace — ale ne u testů a "
            "zkoušek. Podvádění může skončit disciplinární komisí a vyhazovem "
            "z univerzity.",
        ),
        (
            "6️⃣  Nikdo neručí za informace",
            "Je to veřejné místo a veřejná komunita. Ověřuj si, co se dozvíš.",
        ),
        (
            "7️⃣  Role si nastav sám",
            f"Fakultu, ročník a formu studia v <#{CH_VOLBA_STUDIA}>. Je to povinné.",
        ),
        (
            "8️⃣  Než se zeptáš, mrkni na pinned",
            "Odpověď už tam nejspíš je (pin vpravo nahoře, na mobilu pod třemi tečkami).",
        ),
        (
            "9️⃣  Netaguj zbytečně",
            "Tagování rolí nebo většího počtu lidí bez pořádného důvodu může "
            "skončit vyhozením ze serveru.",
        ),
        (
            "🔟  Žádné fake news",
            "Falešný začátek zkoušky, vymyšlené body a podobné vtípky sem nepatří.",
        ),
        (
            "🔒  Zpracování údajů",
            "Potvrzením pravidel souhlasíš se zpracováním svých školních a "
            "osobních údajů (školní login, e-mail, verifikační kód, jméno, "
            "příjmení, fakulta, typ studia, obor, ročník a další).\n"
            "Zároveň souhlasíš s podmínkami platformy Discord: "
            "https://discord.com/terms",
        ),
    ),
    footer="Děkujeme, že pomáháš držet server příjemným místem",
)


ALL_PANELS: tuple[Panel, ...] = (
    STUDY_PANEL,
    GAMES_PANEL,
    UNLOCK_PANEL,
    INFO_PANEL,
    LINKS_PANEL,
    RULES_PANEL,
)

PANELS_BY_KEY = {p.key: p for p in ALL_PANELS}

# Panels that actually assign roles — the only ones needing a persistent view.
INTERACTIVE_PANELS = tuple(p for p in ALL_PANELS if p.rows or p.toggles)


# --------------------------------------------------------------------------- #
# custom_id encoding (pure — tested in tests/test_vsb_panels.py)
# --------------------------------------------------------------------------- #


def build_select_id(panel_key: str, row_key: str) -> str:
    return f"{SELECT_PREFIX}:{panel_key}:{row_key}"


def parse_select_id(custom_id: str) -> tuple[str, str] | None:
    parts = custom_id.split(":")
    if len(parts) != 3 or parts[0] != SELECT_PREFIX:
        return None
    return parts[1], parts[2]


def build_toggle_id(panel_key: str, role_id: int) -> str:
    return f"{BUTTON_PREFIX}:{panel_key}:{role_id}"


def parse_toggle_id(custom_id: str) -> tuple[str, int] | None:
    parts = custom_id.split(":")
    if len(parts) != 3 or parts[0] != BUTTON_PREFIX:
        return None
    try:
        return parts[1], int(parts[2])
    except ValueError:
        return None


def find_row(panel_key: str, row_key: str) -> SelectRow | None:
    panel = PANELS_BY_KEY.get(panel_key)
    if panel is None:
        return None
    for row in panel.rows:
        if row.key == row_key:
            return row
    return None


def validate_panels(panels=ALL_PANELS) -> list[str]:
    """
    Structural problems that Discord would reject at publish time.

    Runs at import in the tests, so a typo in a panel definition is a red test
    rather than a runtime failure in front of the whole server.
    """
    problems: list[str] = []
    for p in panels:
        components = len(p.rows) + (1 if p.toggles else 0)
        if p.links:
            components += (len(p.links) + 4) // 5
        if components > 5:
            problems.append(f"{p.key}: {components} řádků komponent (Discord povoluje 5)")
        if len(p.toggles) > 5:
            problems.append(f"{p.key}: {len(p.toggles)} tlačítek v jednom řádku (max 5)")
        seen_rows: set[str] = set()
        for row in p.rows:
            if row.key in seen_rows:
                problems.append(f"{p.key}: duplicitní klíč řádku {row.key!r}")
            seen_rows.add(row.key)
            if not row.options:
                problems.append(f"{p.key}/{row.key}: žádné volby")
            if len(row.options) > 25:
                problems.append(f"{p.key}/{row.key}: {len(row.options)} voleb (max 25)")
            if row.max_values > len(row.options):
                problems.append(
                    f"{p.key}/{row.key}: max_values {row.max_values} > počet voleb "
                    f"{len(row.options)}"
                )
            if row.min_values > row.max_values:
                problems.append(f"{p.key}/{row.key}: min_values > max_values")
        if len(p.fields) > 25:
            problems.append(f"{p.key}: {len(p.fields)} polí embedu (max 25)")
        for name, value in p.fields:
            if len(value) > 1024:
                problems.append(f"{p.key}: pole {name!r} má {len(value)} znaků (max 1024)")
        if len(p.description) > 4096:
            problems.append(f"{p.key}: popis má {len(p.description)} znaků (max 4096)")
    return problems


def build_embed(panel: Panel) -> discord.Embed:
    embed = discord.Embed(title=panel.title, description=panel.description, color=panel.color)
    for name, value in panel.fields:
        embed.add_field(name=name, value=value, inline=False)
    embed.set_footer(text=f"{panel.footer}  ·  {panel.marker}" if panel.footer else panel.marker)
    return embed


# --------------------------------------------------------------------------- #
# Components
# --------------------------------------------------------------------------- #


async def _apply_role_diff(
    interaction: Interaction, candidate_ids: list[int], selected_ids: set[int]
) -> None:
    """Shared add/remove path for both selects and toggle buttons."""
    guild = interaction.guild
    if guild is None or not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message(
            "Tohle jde použít jen na serveru.", ephemeral=True
        )

    member = interaction.user
    to_add, to_remove = compute_toggle_diff(
        candidate_ids, {r.id for r in member.roles}, selected_ids
    )
    me = guild.me
    bot_top = me.top_role.position if me else 0

    def resolve(rid: int) -> discord.Role | None:
        role = guild.get_role(rid)
        if role is None:
            return None
        if not is_role_assignable(
            role_managed=role.managed,
            role_is_default=role.is_default(),
            role_position=role.position,
            bot_top_position=bot_top,
            role_is_admin=role_has_admin(role),
        ):
            return None
        return role

    add_roles = [r for rid in to_add if (r := resolve(rid)) is not None]
    remove_roles = [r for rid in to_remove if (r := resolve(rid)) is not None]
    skipped = (len(to_add) + len(to_remove)) - (len(add_roles) + len(remove_roles))

    try:
        if add_roles:
            await member.add_roles(*add_roles, reason="VŠB panel")
        if remove_roles:
            await member.remove_roles(*remove_roles, reason="VŠB panel")
    except discord.Forbidden:
        return await interaction.response.send_message(
            "Nemám oprávnění tyhle role upravit. Napiš prosím administrátorovi.",
            ephemeral=True,
        )
    except discord.HTTPException as e:
        logger.warning("VŠB panel role edit failed: %s", e)
        return await interaction.response.send_message(
            "Něco se pokazilo, zkus to prosím znovu.", ephemeral=True
        )

    parts = []
    if add_roles:
        parts.append("přidáno: " + ", ".join(f"**{r.name}**" for r in add_roles))
    if remove_roles:
        parts.append("odebráno: " + ", ".join(f"**{r.name}**" for r in remove_roles))
    msg = ("✅ " + "; ".join(parts)) if parts else "Beze změny."
    if skipped:
        msg += f"\n⚠️ {skipped} roli/í jsem nemohl upravit (je výš než já)."
    await interaction.response.send_message(msg, ephemeral=True)


class _PanelSelect(discord.ui.Select):
    def __init__(self, panel: Panel, row: SelectRow):
        self.panel_key = panel.key
        self.row_key = row.key
        super().__init__(
            placeholder=row.placeholder,
            min_values=row.min_values,
            max_values=min(row.max_values, len(row.options)),
            custom_id=build_select_id(panel.key, row.key),
            options=[
                discord.SelectOption(
                    label=o.label[:100],
                    value=str(o.role_id),
                    description=(o.description or None) and o.description[:100],
                    emoji=o.emoji,
                )
                for o in row.options
            ],
        )

    async def callback(self, interaction: Interaction):
        # Re-read the row from the definition rather than trusting instance
        # state: after a restart the view is rebuilt from code, and this keeps a
        # redeployed panel authoritative over whatever the message was built with.
        row = find_row(self.panel_key, self.row_key)
        if row is None:
            return await interaction.response.send_message(
                "Tenhle panel už neexistuje. Napiš prosím administrátorovi.", ephemeral=True
            )
        candidate_ids = [o.role_id for o in row.options]
        selected = {int(v) for v in self.values if v.isdigit()} & set(candidate_ids)
        await _apply_role_diff(interaction, candidate_ids, selected)


class _ToggleButton(discord.ui.Button):
    def __init__(self, panel: Panel, option: RoleOption):
        super().__init__(
            label=option.label,
            emoji=option.emoji,
            style=discord.ButtonStyle.success,
            custom_id=build_toggle_id(panel.key, option.role_id),
        )
        self.role_id = option.role_id

    async def callback(self, interaction: Interaction):
        if not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "Tohle jde použít jen na serveru.", ephemeral=True
            )
        held = any(r.id == self.role_id for r in interaction.user.roles)
        # Toggle: selecting nothing removes it, selecting it adds it.
        selected = set() if held else {self.role_id}
        await _apply_role_diff(interaction, [self.role_id], selected)


class PanelView(discord.ui.View):
    """Persistent view for one panel. custom_ids carry no message id."""

    def __init__(self, panel: Panel):
        super().__init__(timeout=None)
        for row in panel.rows:
            self.add_item(_PanelSelect(panel, row))
        for option in panel.toggles:
            self.add_item(_ToggleButton(panel, option))
        for link in panel.links:
            self.add_item(
                discord.ui.Button(
                    label=link.label,
                    url=link.url,
                    emoji=link.emoji,
                    style=discord.ButtonStyle.link,
                )
            )


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


@dataclass
class PublishResult:
    panel_key: str
    action: str
    detail: str = ""
    message_id: int = 0


class VSBPanelsCog(commands.Cog):
    """Publishes the standing panels and serves the /vsb-panels staff commands."""

    async def interaction_check(self, interaction: Interaction) -> bool:
        """Staff only. default_permissions can be overridden per server, and
        ``cleanup`` deletes messages, so the permission is enforced here too."""
        perms = getattr(interaction.user, "guild_permissions", None)
        return bool(interaction.guild is not None and perms and perms.manage_guild)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # on_ready fires again after every gateway RESUME; publish once.
        self._published = False

    async def cog_load(self):
        problems = validate_panels()
        if problems:
            for p in problems:
                logger.error("[VŠB panels] definice je vadná: %s", p)
        # Register persistent views so buttons keep working after a restart.
        for panel in INTERACTIVE_PANELS:
            try:
                self.bot.add_view(PanelView(panel))
            except Exception as e:
                logger.error("[VŠB panels] add_view %s selhalo: %s", panel.key, e)
        logger.info("[VŠB panels] %d persistentních view registrováno", len(INTERACTIVE_PANELS))

    @commands.Cog.listener()
    async def on_ready(self):
        """
        Keep the standing panels in sync with the code.

        publish_panel() finds our own message by its footer marker and edits it
        in place, so this is idempotent — editing a panel's text and deploying
        is enough to update the server. Set VSB_PANELS_AUTOPUBLISH=false to
        manage them by hand via /vsb-panels publish instead.
        """
        if os.getenv("VSB_PANELS_AUTOPUBLISH", "true").lower() not in ("1", "true", "yes"):
            return
        if self._published:
            return
        self._published = True
        for panel in ALL_PANELS:
            res = await self.publish_panel(panel)
            log = logger.error if res.action == "chyba" else logger.info
            log("[VŠB panels] %s: %s %s", panel.key, res.action, res.detail)

    # ---------------- publishing ----------------

    async def publish_panel(self, panel: Panel, *, replace: bool = True) -> PublishResult:
        """
        Post the panel, or edit ours in place if it is already there.

        Idempotent, so re-running after a redeploy does not litter the channel
        with duplicates.
        """
        channel = self.bot.get_channel(panel.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(panel.channel_id)
            except discord.HTTPException as e:
                return PublishResult(panel.key, "chyba", f"kanál nedostupný: {e}")
        if not isinstance(channel, discord.abc.Messageable):
            return PublishResult(panel.key, "chyba", "kanál není textový")

        embed = build_embed(panel)
        view = PanelView(panel)

        try:
            async for msg in channel.history(limit=100, oldest_first=True):
                if (
                    self.bot.user
                    and msg.author.id == self.bot.user.id
                    and msg.embeds
                    and panel.marker in (msg.embeds[0].footer.text or "")
                ):
                    if replace:
                        await msg.edit(embed=embed, view=view)
                        return PublishResult(panel.key, "aktualizován", message_id=msg.id)
                    return PublishResult(panel.key, "přeskočen", "už existuje", msg.id)
            sent = await channel.send(embed=embed, view=view)
            return PublishResult(panel.key, "publikován", message_id=sent.id)
        except discord.HTTPException as e:
            return PublishResult(panel.key, "chyba", str(e))

    # ---------------- commands ----------------

    vsb = app_commands.Group(
        name="vsb-panels",
        description="Manage the standing VŠB panels (roles, info, rules)",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @vsb.command(name="publish", description="Publish or update the panels")
    @app_commands.describe(panel="A specific panel, or empty for all")
    async def publish(self, interaction: Interaction, panel: str | None = None):
        await interaction.response.defer(ephemeral=True)
        targets = [PANELS_BY_KEY[panel]] if panel in PANELS_BY_KEY else list(ALL_PANELS)
        lines = []
        for p in targets:
            res = await self.publish_panel(p)
            icon = {"publikován": "🆕", "aktualizován": "♻️", "chyba": "❌"}.get(res.action, "•")
            lines.append(f"{icon} **{p.key}** — {res.action} {res.detail}".strip())
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @publish.autocomplete("panel")
    async def _panel_ac(self, interaction: Interaction, current: str):
        return [
            app_commands.Choice(name=k, value=k)
            for k in PANELS_BY_KEY
            if current.lower() in k.lower()
        ][:25]

    # ---------------- Vratny cleanup ----------------

    @vsb.command(
        name="cleanup",
        description="Delete messages of the old Vrátný bot (preview by default)",
    )
    @app_commands.rename(potvrdit="confirm")
    @app_commands.describe(
        potvrdit="Set to True to really delete. Otherwise only a preview is shown."
    )
    async def cleanup(self, interaction: Interaction, potvrdit: bool = False):
        await interaction.response.defer(ephemeral=True)
        found = await self.scan_vratny_messages()
        total = sum(len(v) for v in found.values())

        if total == 0:
            return await interaction.followup.send("Po Vrátném už nic nezbylo. ✅", ephemeral=True)

        lines = [f"<#{cid}> — **{len(msgs)}** zpráv" for cid, msgs in sorted(found.items())]
        if not potvrdit:
            return await interaction.followup.send(
                f"**Náhled** — našel jsem {total} zpráv od Vrátného:\n"
                + "\n".join(lines)
                + "\n\nSmazání je nevratné. Spusť znovu s `confirm: True`.",
                ephemeral=True,
            )

        backup = await self.backup_vratny_messages(found)
        deleted, failed = await self.delete_vratny_messages(found)
        await interaction.followup.send(
            f"🗑️ Smazáno **{deleted}** zpráv"
            + (f", **{failed}** se nepodařilo" if failed else "")
            + f".\nZáloha: `{backup}`",
            ephemeral=True,
        )

    async def scan_vratny_messages(self) -> dict[int, list[discord.Message]]:
        """
        Find every remaining message authored by the old bot.

        Scans from the oldest message forward: Vratny stopped posting in 2021,
        so its output sits at the start of each channel.
        """
        found: dict[int, list[discord.Message]] = {}
        for channel_id in VRATNY_CHANNELS:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except discord.HTTPException:
                    continue
            if not isinstance(channel, discord.abc.Messageable):
                continue
            hits: list[discord.Message] = []
            try:
                async for msg in channel.history(limit=400, oldest_first=True):
                    if msg.author.id == VRATNY_USER_ID:
                        hits.append(msg)
            except discord.HTTPException as e:
                logger.warning("[VŠB panels] cleanup scan %s: %s", channel_id, e)
                continue
            if hits:
                found[channel_id] = hits
        return found

    async def backup_vratny_messages(self, found: dict[int, list[discord.Message]]) -> str:
        """
        Dump the content to disk before deleting.

        Deletion is irreversible and this includes the 2020 news archive, so a
        copy exists even though the owner explicitly asked for a full wipe.
        """
        payload = {
            str(channel_id): [
                {
                    "id": str(m.id),
                    "created_at": m.created_at.isoformat(),
                    "content": m.content,
                    "embeds": [e.to_dict() for e in m.embeds],
                }
                for m in msgs
            ]
            for channel_id, msgs in found.items()
        }
        path = VRATNY_BACKUP_PATH
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            return path
        except OSError as e:
            logger.error("[VŠB panels] backup failed: %s", e)
            return f"ZÁLOHA SELHALA: {e}"

    async def delete_vratny_messages(
        self, found: dict[int, list[discord.Message]]
    ) -> tuple[int, int]:
        deleted = failed = 0
        for msgs in found.values():
            for msg in msgs:
                try:
                    # One-by-one, not bulk: bulk delete refuses messages older
                    # than 14 days and these are from 2020-2021.
                    await msg.delete()
                    deleted += 1
                except discord.HTTPException as e:
                    logger.warning("[VŠB panels] delete %s failed: %s", msg.id, e)
                    failed += 1
        return deleted, failed

    @vsb.command(name="status", description="Overview of the defined panels")
    async def status(self, interaction: Interaction):
        problems = validate_panels()
        embed = discord.Embed(
            title="🧩 VŠB panely",
            color=discord.Color.red() if problems else discord.Color.green(),
        )
        for p in ALL_PANELS:
            roles = sum(len(r.options) for r in p.rows) + len(p.toggles)
            embed.add_field(
                name=f"{p.key}",
                value=(
                    f"<#{p.channel_id}>\n"
                    f"{len(p.rows)} nabídek, {roles} rolí, {len(p.links)} odkazů"
                ),
                inline=True,
            )
        embed.add_field(
            name="Kontrola definic",
            value="✅ bez problémů" if not problems else "❌ " + "\n".join(problems)[:1000],
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(VSBPanelsCog(bot))
