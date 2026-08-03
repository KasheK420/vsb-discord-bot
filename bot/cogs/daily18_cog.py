# bot/cogs/daily18_cog.py
#
# Denní příspěvky do 18+ místností: holka dne, kluk dne, sranda dne a anime.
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
# 4. **Jen ověření tvůrci** u obsahu se skutečnými lidmi. U fotky skutečného
#    člověka nejde ověřit souhlas ani věk; jediné, co je vůbec k dispozici, je
#    odznak `verified` na RedGifs, na který ta služba vyžaduje doložení
#    totožnosti. Kategorie navíc vybírá člověk, ne náhoda.
#
# Když cokoli z toho selže, dnešní příspěvek se **nepošle**. Mlčení je v téhle
# místnosti vždycky levnější než omyl.
from __future__ import annotations

import io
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
#
# Osmá ranní: příspěvek dne má na serveru pro studenty smysl ráno, ne večer.
# Není to přesný čas odeslání — smyčka běží po čtvrthodinách a pošle při prvním
# průchodu po téhle hodině (viz `ma_se_poslat`).
HODINA = _env_int("DAILY18_HOUR", 8)

# Jak často se kontroluje, jestli už je čas. Čtvrthodina stačí: příspěvek dne
# nikoho netlačí na minuty a řidší smyčka znamená méně dotazů do DB.
KONTROLA_MINUT = 15


class Krmivo:
    """Jeden denní příspěvek: kam, co a jak se to jmenuje."""

    def __init__(self, klic: str, kanal_id: int, druh: str, nadpis: str):
        self.klic = klic
        self.kanal_id = kanal_id
        self.druh = druh  # anime | redgifs
        self.nadpis = nadpis


def _krmiva() -> list[Krmivo]:
    """Co se posílá a kam. ID kanálů jdou přebít přes prostředí."""
    return [
        Krmivo(
            "holka",
            _env_int("DAILY18_CHANNEL_GIRL", 840382046983159808),
            "redgifs",
            "💃 Holka dne",
        ),
        Krmivo(
            "kluk",
            _env_int("DAILY18_CHANNEL_BOY", 883397179887210566),
            "redgifs",
            "🕺 Kluk dne",
        ),
        Krmivo(
            "sranda",
            _env_int("DAILY18_CHANNEL_FUN", 878010477215633478),
            "redgifs",
            "😂 Sranda dne",
        ),
        Krmivo(
            "anime",
            _env_int("DAILY18_CHANNEL_ANIME", 878010659424583711),
            "anime",
            "🐱 Kočkoholka dne",
        ),
    ]


#: Kategorie na RedGifs pro holku a kluka dne.
#:
#: Výchozí hodnoty jsou vybrané podle toho, kolik mají **ověřených** tvůrců —
#: naměřeno 2026-08-03 na vzorku 40 výsledků z každé kategorie. `Twink` a
#: `Muscle` vedly s 26 a 25 ověřenými, `Boobs` a `Babe` se 17 a 12; naopak
#: `Amateur` jen 3 a `Hunk` taky 3, takže ty ve výchozím seznamu nejsou.
#: Jde je přebít přes prostředí, když se ukáže, že se něco nehodí.
TAGY_HOLKA = _env_seznam("DAILY18_TAGS_GIRL") or ["Boobs", "Babe", "Cute", "Girlfriend"]
TAGY_KLUK = _env_seznam("DAILY18_TAGS_BOY") or ["Twink", "Muscle", "Gay", "Male"]

#: Kategorie pro srandičky.
#:
#: `Funny Porn` je na RedGifs skutečná kategorie a mezi tagy jejích výsledků se
#: opakuje `r/NSFWFunny` — je to obsah z toho subredditu zrcadlený sem, tedy
#: přesně ten žánr, jen dostupný bez Redditu (28 z 59 ověřených, naměřeno
#: 2026-08-03). `Silly` má lepší podíl ověřených (44 z 57), ale jeho výsledky
#: mají jen obecné tagy, takže vtipné být nemusí — proto je až za nimi.
TAGY_SRANDA = _env_seznam("DAILY18_TAGS_FUN") or ["Funny Porn", "Funny", "Silly"]

#: Který seznam kategorií patří ke kterému krmivu.
#:
#: Slovník, a ne řetěz podmínek: přidání dalšího krmiva je pak jeden řádek
#: a nedá se zapomenout na jedno ze dvou míst, kde se to dřív rozhodovalo.
TAGY_PODLE_KRMIVA = {
    "holka": TAGY_HOLKA,
    "kluk": TAGY_KLUK,
    "sranda": TAGY_SRANDA,
}

#: Posílat jen od tvůrců s ověřenou totožností.
#:
#: Tohle je u obsahu se skutečnými lidmi jediná kontrola, která něco znamená —
#: RedGifs na ten odznak vyžaduje doložení totožnosti. Vypnout jde přes
#: prostředí, ale je to špatný nápad: bez něj se do místnosti dostane cokoli,
#: co kdo nahrál, a o souhlasu zobrazené osoby se nedá říct vůbec nic.
JEN_OVERENI = (os.getenv("DAILY18_VERIFIED_ONLY", "1") or "1").lower() not in {
    "0",
    "false",
    "ne",
}


class Daily18Cog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.service = Daily18Service()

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
        """(argumenty pro ``send``, klíč k zapamatování) nebo ``(None, None)``.

        Vrací se rovnou kwargs, a ne embed: u RedGifs se kromě embedu posílá
        i video jako příloha, a to se do jednoho embedu nevejde. Do embedu se
        `.mp4` dát nedá vůbec — `set_image` umí jen obrázky. U anime jde
        o statický obrázek, takže tam stačí embed samotný.
        """
        if krmivo.druh == "anime":
            p = await self.service.anime_obrazek(videne)
            if not p:
                return None, None
            emb = discord.Embed(title=krmivo.nadpis, color=discord.Color.magenta())
            emb.set_image(url=p["soubor"])
            emb.add_field(name="Zdroj", value=f"[{p['zdroj']} #{p['id']}]({p['odkaz']})")
            emb.set_footer(text="Automatický denní příspěvek • /daily18")
            return {"embed": emb}, p["klic"]

        if krmivo.druh == "redgifs":
            tagy = TAGY_PODLE_KRMIVA.get(krmivo.klic, [])
            p = await self.service.redgifs_video(
                tagy=tagy, uz_videne=videne, jen_overene=JEN_OVERENI
            )
            if not p:
                return None, None
            # Metadata si nese payload s sebou; text složí `_ozdob`, až bude
            # znát pořadové číslo a zajímavost.
            return {"_meta": p, "_krmivo": krmivo}, p["klic"]

        logger.warning("[Daily18] neznámý druh krmiva %r", krmivo.druh)
        return None, None

    async def _ozdob(self, payload: dict, krmivo: Krmivo, pool) -> None:
        """Doplní pořadové číslo a zajímavost a dorovná payload do finální podoby.

        U RedGifs se posílá **odkaz na stránku videa**, ne na soubor .mp4.
        Rozdíl je zásadní a stál dvě verze: soubor Discord vykreslí jako holou
        přílohu vedle zprávy, kdežto ze stránky si přes OpenGraph poskládá
        vlastní embed s přehrávačem (ověřeno — `type: video`, `provider:
        RedGIFs`). Video je pak uvnitř embedu, ne vedle něj.

        Vlastní embed se k tomu přidat nedá: Discord by ukázal dva. Popisky
        proto jdou textem nad odkaz.
        """
        poradi = await Daily18Queries.dalsi_poradi(pool, krmivo.klic)
        cislo = f" #{poradi}" if poradi else ""
        fakt = await self.service.fakt()

        meta = payload.pop("_meta", None)
        payload.pop("_krmivo", None)

        if meta is not None:
            odznak = " ✅" if JEN_OVERENI else ""
            emb = discord.Embed(
                title=f"{krmivo.nadpis}{cislo}",
                url=meta["odkaz"],
                color=discord.Color.dark_red(),
            )
            emb.add_field(name="Kategorie", value=meta["tag"], inline=True)
            emb.add_field(
                name="Tvůrce", value=f"[{meta['autor']}]({meta['odkaz']}){odznak}", inline=True
            )
            if fakt:
                emb.add_field(name="💡 Věděli jste?", value=fakt, inline=False)
            emb.set_footer(
                text="RedGifs • ověřený tvůrce • /daily18" if JEN_OVERENI else "RedGifs • /daily18"
            )

            # Video jako GIF přímo v embedu.
            #
            # Discord botovi nedovolí vložit do embedu video — pole `video`
            # ze zprávy zahodí (ověřeno). GIF je ale obrázek, a ten do embedu
            # patří, takže tudy se pohyb dovnitř dostane. Platí se kvalitou
            # a zvukem; za to je všechno v jednom rámečku s číslem, kategorií
            # a zajímavostí.
            gif = None
            mp4 = await self.service.stahni(meta["video"])
            if mp4:
                gif = await self.service.video_na_gif(mp4)

            if gif:
                # Jméno podle krmiva: "Holka dne" s přílohou `sranda.gif`
                # vypadá jako omyl a v Discordu je ten název vidět.
                jmeno = f"{krmivo.klic}.gif"
                emb.set_image(url=f"attachment://{jmeno}")
                payload["embed"] = emb
                payload["file"] = discord.File(io.BytesIO(gif), filename=jmeno)
                return

            # Převod se nepovedl (velké video, výpadek, ffmpeg) — statický
            # náhled a odkaz. Rámeček vypadá stejně, jen se nehýbe.
            if meta.get("nahled"):
                emb.set_image(url=meta["nahled"])
            emb.description = f"▶️ **[Přehrát video]({meta['odkaz']})**"
            payload["embed"] = emb
            return

        # Anime: obrázek do embedu patří, tam se nic přepisovat nemusí.
        emb = payload.get("embed")
        if emb is not None:
            if cislo:
                emb.title = f"{emb.title}{cislo}"
            if fakt:
                emb.add_field(name="💡 Věděli jste?", value=fakt, inline=False)

    async def posli(self, krmivo: Krmivo, *, rucne: bool = False) -> str:
        """Pošle jeden příspěvek. Vrací větu o tom, co se stalo (jde do /daily18)."""
        kanal = await self._overeny_kanal(krmivo.kanal_id)
        if kanal is None:
            return "kanál není dostupný nebo není označený 18+"

        if krmivo.druh == "redgifs":
            tagy = TAGY_PODLE_KRMIVA.get(krmivo.klic, [])
            if not tagy:
                return "nenastavené kategorie (DAILY18_TAGS_*)"

        pool = database_service.pool
        videne = await Daily18Queries.videne(pool, krmivo.klic)
        payload, klic = await self._priprav(krmivo, videne)
        if payload is None:
            return "zdroj nevrátil nic použitelného"

        # Číslo a zajímavost až tady, po úspěšné přípravě.
        #
        # Číslo se přiděluje až ve chvíli, kdy je co poslat — kdyby se bralo
        # dřív, každý den bez použitelného obsahu by v číselné řadě udělal díru
        # a v kanálu by to vypadalo, že se příspěvky ztrácejí.
        await self._ozdob(payload, krmivo, pool)

        try:
            await kanal.send(**payload)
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
            name="Skuteční lidé",
            value=(
                "RedGifs, "
                + ("jen ✅ ověření tvůrci" if JEN_OVERENI else "⚠️ i neověření")
                + " — bez klíče, bez registrace"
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
            if krmivo.druh == "redgifs":
                tagy = TAGY_PODLE_KRMIVA.get(krmivo.klic, [])
                radky.append(f"Kategorie: {', '.join(tagy) if tagy else '⚠️ nenastavené'}")
            emb.add_field(name=krmivo.nadpis, value="\n".join(radky), inline=False)
        await interaction.followup.send(embed=emb, ephemeral=True)

    @daily18.command(name="post_now", description="Post one feed immediately (test)")
    @app_commands.describe(feed="Which feed to post")
    @app_commands.choices(
        feed=[
            app_commands.Choice(name="holka", value="holka"),
            app_commands.Choice(name="kluk", value="kluk"),
            app_commands.Choice(name="sranda", value="sranda"),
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
            app_commands.Choice(name="sranda", value="sranda"),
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
