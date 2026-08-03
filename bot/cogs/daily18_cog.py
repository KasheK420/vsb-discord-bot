# bot/cogs/daily18_cog.py
#
# Denní příspěvky do 18+ místností: holka dne, kluk dne, vtip dne a anime.
#
# Čtyři pojistky, každá proti jinému způsobu, jak by to mohlo dopadnout špatně
# ------------------------------------------------------------------------------
# 1. **Kanál musí být na Discordu označený jako věkově omezený.** Kontroluje se
#    před každým odesláním, ne jen při startu — příznak jde na Discordu kdykoli
#    vypnout a nikdo by si nevšiml, že se tím z 18+ kanálu stal obyčejný. Bez
#    téhle kontroly by stačilo jedno omylem odkliknuté nastavení k porušení
#    Discord ToS, a bot už jednou v karanténě byl.
#
# 2. **Filtr obsahu** (`bot/utils/daily18_logic.py`) — hlavně dětský obsah,
#    který booru weby běžně hostují a který je v ČR trestný i kreslený.
#
# 3. **Deduplikace v databázi** — bez ní by po restartu chodilo dokola totéž.
#
# 4. **Kurátorovaný seznam subredditů** pro obsah se skutečnými lidmi. Náhodné
#    hledání po Redditu tady nemá co dělat: u fotky skutečného člověka nejde
#    ověřit souhlas ani věk, takže jediné, co se s tím dá dělat, je omezit se
#    na místa, která někdo vědomě schválil a která mají vlastní moderaci.
#
# Když cokoli z toho selže, dnešní příspěvek se **nepošle**. Mlčení je v téhle
# místnosti vždycky levnější než omyl.
from __future__ import annotations

import logging
import os
from datetime import datetime

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.daily18_queries import Daily18Queries
from bot.services.daily18_service import Daily18Service
from bot.services.logging_service import LogLevel
from bot.utils.daily18_logic import ma_se_poslat

logger = logging.getLogger(__name__)


def _env_int(jmeno: str, vychozi: int) -> int:
    try:
        return int(os.getenv(jmeno, "") or vychozi)
    except ValueError:
        logger.warning("[Daily18] %s není číslo, beru %s", jmeno, vychozi)
        return vychozi


def _env_seznam(jmeno: str) -> list[str]:
    """Čárkou oddělený seznam z prostředí. Prázdno = funkce se nezapne."""
    return [x.strip() for x in (os.getenv(jmeno, "") or "").split(",") if x.strip()]


# Hodina (0-23), kdy se posílá. Jedna pro všechny kanály — víc nastavení by
# znamenalo víc věcí, které jdou nastavit špatně.
HODINA = _env_int("DAILY18_HOUR", 18)

# Jak často se kontroluje, jestli už je čas. Čtvrthodina stačí: příspěvek dne
# nikoho netlačí na minuty a řidší smyčka znamená méně dotazů do DB.
KONTROLA_MINUT = 15


class Krmivo:
    """Jeden denní příspěvek: kam, co a jak se to jmenuje."""

    def __init__(self, klic: str, kanal_id: int, druh: str, nadpis: str):
        self.klic = klic
        self.kanal_id = kanal_id
        self.druh = druh  # anime | reddit | vtip
        self.nadpis = nadpis


def _krmiva() -> list[Krmivo]:
    """Co se posílá a kam. ID kanálů jdou přebít přes prostředí."""
    return [
        Krmivo(
            "holka",
            _env_int("DAILY18_CHANNEL_GIRL", 840382046983159808),
            "reddit",
            "💃 Holka dne",
        ),
        Krmivo(
            "kluk",
            _env_int("DAILY18_CHANNEL_BOY", 883397179887210566),
            "reddit",
            "🕺 Kluk dne",
        ),
        Krmivo(
            "vtip",
            _env_int("DAILY18_CHANNEL_JOKE", 878010477215633478),
            "vtip",
            "😏 Sprostý vtip dne",
        ),
        Krmivo(
            "anime",
            _env_int("DAILY18_CHANNEL_ANIME", 878010659424583711),
            "anime",
            "🐱 Kočkoholka dne",
        ),
    ]


#: Subreddity pro holku/kluka dne. Bez nastavení se ta dvě krmiva **nezapnou**.
#:
#: Schválně bez zabudovaného výchozího seznamu: obsah se skutečnými lidmi má
#: chodit jen odtamtud, kde to někdo vědomě povolil. Zabudovaný seznam by se
#: časem stal „tím, co tam prostě je", a nikdo by ho už neprošel.
SUBY_HOLKA = _env_seznam("DAILY18_SUBS_GIRL")
SUBY_KLUK = _env_seznam("DAILY18_SUBS_BOY")


class Daily18Cog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.service = Daily18Service(ai_service=getattr(bot, "ai_service", None))

    async def cog_load(self):
        await Daily18Queries.ensure_schema(database_service.pool)
        if not self.smycka.is_running():
            self.smycka.start()

    async def cog_unload(self):
        self.smycka.cancel()
        await self.service.close()

    # ----------------------------------------------------------------- #
    # Pojistka: kanál musí být 18+
    # ----------------------------------------------------------------- #

    async def _overeny_kanal(self, kanal_id: int) -> discord.TextChannel | None:
        """Kanál, do kterého se **smí** poslat obsah pro dospělé.

        ``None`` znamená nesmí, a je jedno proč. Kontroluje se při každém
        odeslání, protože příznak 18+ jde na Discordu kdykoli vypnout — a kdyby
        se to stalo, bez téhle kontroly by bot vesele posílal dál do kanálu,
        který už mezi věkově omezené nepatří.
        """
        kanal = self.bot.get_channel(kanal_id)
        if kanal is None:
            try:
                kanal = await self.bot.fetch_channel(kanal_id)
            except discord.HTTPException as e:
                logger.warning("[Daily18] kanál %s nedostupný: %s", kanal_id, e)
                return None
        if not isinstance(kanal, discord.TextChannel):
            logger.warning("[Daily18] kanál %s není textový", kanal_id)
            return None
        if not kanal.is_nsfw():
            logger.error(
                "[Daily18] ODMÍTNUTO: kanál #%s (%s) NENÍ označený jako 18+. "
                "Dokud to někdo nezapne v nastavení kanálu, nic se sem posílat "
                "nebude.",
                kanal.name,
                kanal_id,
            )
            return None
        return kanal

    # ----------------------------------------------------------------- #
    # Sestavení příspěvku
    # ----------------------------------------------------------------- #

    async def _priprav(self, krmivo: Krmivo, videne: set[str]):
        """(embed, klíč k zapamatování) nebo ``(None, None)``."""
        if krmivo.druh == "anime":
            p = await self.service.anime_obrazek(videne)
            if not p:
                return None, None
            emb = discord.Embed(title=krmivo.nadpis, color=discord.Color.magenta())
            emb.set_image(url=p["soubor"])
            emb.add_field(name="Zdroj", value=f"[{p['zdroj']} #{p['id']}]({p['odkaz']})")
            emb.set_footer(text="Automatický denní příspěvek • /daily18")
            return emb, p["klic"]

        if krmivo.druh == "reddit":
            suby = SUBY_HOLKA if krmivo.klic == "holka" else SUBY_KLUK
            p = await self.service.reddit_obrazek(
                client_id=os.getenv("REDDIT_CLIENT_ID", ""),
                secret=os.getenv("REDDIT_CLIENT_SECRET", ""),
                subreddity=suby,
                uz_videne=videne,
            )
            if not p:
                return None, None
            emb = discord.Embed(title=krmivo.nadpis, color=discord.Color.dark_red())
            emb.set_image(url=p["soubor"])
            emb.add_field(name="Zdroj", value=f"[r/{p['sub']}]({p['odkaz']})")
            emb.set_footer(text="Automatický denní příspěvek • /daily18")
            return emb, p["klic"]

        text = await self.service.vtip()
        if not text:
            return None, None
        emb = discord.Embed(title=krmivo.nadpis, description=text, color=discord.Color.orange())
        emb.set_footer(text="Vygenerováno AI • /daily18")
        # Vtip se negeneruje ze seznamu, takže není co deduplikovat.
        return emb, None

    async def posli(self, krmivo: Krmivo, *, rucne: bool = False) -> str:
        """Pošle jeden příspěvek. Vrací větu o tom, co se stalo (jde do /daily18)."""
        kanal = await self._overeny_kanal(krmivo.kanal_id)
        if kanal is None:
            return "kanál není dostupný nebo není označený 18+"

        if krmivo.druh == "reddit":
            suby = SUBY_HOLKA if krmivo.klic == "holka" else SUBY_KLUK
            if not suby:
                return "nenastavené subreddity (DAILY18_SUBS_*)"
            if not (os.getenv("REDDIT_CLIENT_ID") and os.getenv("REDDIT_CLIENT_SECRET")):
                return "chybí REDDIT_CLIENT_ID/SECRET"

        pool = database_service.pool
        videne = await Daily18Queries.videne(pool, krmivo.klic)
        emb, klic = await self._priprav(krmivo, videne)
        if emb is None:
            return "zdroj nevrátil nic použitelného"

        try:
            await kanal.send(embed=emb)
        except discord.HTTPException as e:
            logger.warning("[Daily18] odeslání %s selhalo: %s", krmivo.klic, e)
            return f"odeslání selhalo: {e}"

        if klic:
            await Daily18Queries.zapamatuj(pool, krmivo.klic, klic)
        if not rucne:
            await Daily18Queries.zapis_odeslani(pool, krmivo.klic, datetime.now().date())
        return "odesláno"

    # ----------------------------------------------------------------- #
    # Smyčka
    # ----------------------------------------------------------------- #

    @tasks.loop(minutes=KONTROLA_MINUT)
    async def smycka(self):
        pool = database_service.pool
        ted = datetime.now()
        for krmivo in _krmiva():
            try:
                posledni, pauza = await Daily18Queries.stav(pool, krmivo.klic)
                if pauza:
                    continue
                if not ma_se_poslat(ted=ted, hodina=HODINA, posledni=posledni):
                    continue
                vysledek = await self.posli(krmivo)
                logger.info("[Daily18] %s: %s", krmivo.klic, vysledek)
                if vysledek != "odesláno" and self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="Daily 18+",
                        title=f"Denní příspěvek „{krmivo.klic}“ se nepovedl",
                        description=vysledek,
                        level=LogLevel.WARNING,
                    )
            except Exception as e:
                logger.warning("[Daily18] %s spadlo: %s", krmivo.klic, e)

        try:
            smazano = await Daily18Queries.uklid(pool)
            if smazano:
                logger.info("[Daily18] úklid historie: %d záznamů", smazano)
        except Exception as e:
            logger.debug("[Daily18] úklid selhal: %s", e)

    @smycka.before_loop
    async def _pockej(self):
        await self.bot.wait_until_ready()

    # ----------------------------------------------------------------- #
    # Příkazy
    # ----------------------------------------------------------------- #

    daily18 = app_commands.Group(
        name="daily18",
        description="Daily posts in age-restricted channels",
        default_permissions=discord.Permissions(manage_guild=True),
    )

    @daily18.command(name="status", description="Show configuration and state")
    async def status(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        pool = database_service.pool
        emb = discord.Embed(title="🔞 Denní příspěvky", color=discord.Color.blurple())
        emb.add_field(name="Hodina odeslání", value=f"{HODINA}:00", inline=True)
        emb.add_field(
            name="Reddit",
            value=(
                "✅ nastaven"
                if os.getenv("REDDIT_CLIENT_ID") and os.getenv("REDDIT_CLIENT_SECRET")
                else "⚠️ chybí REDDIT_CLIENT_ID/SECRET"
            ),
            inline=True,
        )
        for krmivo in _krmiva():
            posledni, pauza = await Daily18Queries.stav(pool, krmivo.klic)
            kanal = self.bot.get_channel(krmivo.kanal_id)
            nsfw = "✅ 18+" if isinstance(kanal, discord.TextChannel) and kanal.is_nsfw() else "❌"
            radky = [
                f"Kanál: <#{krmivo.kanal_id}> {nsfw}",
                f"Naposledy: {posledni or '—'}",
                f"Stav: {'⏸️ pozastaveno' if pauza else '▶️ běží'}",
            ]
            if krmivo.druh == "reddit":
                suby = SUBY_HOLKA if krmivo.klic == "holka" else SUBY_KLUK
                radky.append(f"Subreddity: {', '.join(suby) if suby else '⚠️ nenastavené'}")
            emb.add_field(name=krmivo.nadpis, value="\n".join(radky), inline=False)
        await interaction.followup.send(embed=emb, ephemeral=True)

    @daily18.command(name="post_now", description="Post one feed immediately (test)")
    @app_commands.describe(feed="Which feed to post")
    @app_commands.choices(
        feed=[
            app_commands.Choice(name="holka", value="holka"),
            app_commands.Choice(name="kluk", value="kluk"),
            app_commands.Choice(name="vtip", value="vtip"),
            app_commands.Choice(name="anime", value="anime"),
        ]
    )
    async def post_now(self, interaction: Interaction, feed: app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=True)
        krmivo = next((k for k in _krmiva() if k.klic == feed.value), None)
        if krmivo is None:
            return await interaction.followup.send("Neznámé krmivo.", ephemeral=True)
        # rucne=True: ruční test nesmí spotřebovat dnešní automatický příspěvek.
        vysledek = await self.posli(krmivo, rucne=True)
        await interaction.followup.send(f"**{krmivo.nadpis}** → {vysledek}", ephemeral=True)

    @daily18.command(name="pause", description="Pause or resume a feed")
    @app_commands.choices(
        feed=[
            app_commands.Choice(name="holka", value="holka"),
            app_commands.Choice(name="kluk", value="kluk"),
            app_commands.Choice(name="vtip", value="vtip"),
            app_commands.Choice(name="anime", value="anime"),
        ]
    )
    async def pause(self, interaction: Interaction, feed: app_commands.Choice[str], paused: bool):
        await Daily18Queries.nastav_pauzu(database_service.pool, feed.value, paused)
        await interaction.response.send_message(
            f"**{feed.value}** → {'⏸️ pozastaveno' if paused else '▶️ běží'}", ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(Daily18Cog(bot))
