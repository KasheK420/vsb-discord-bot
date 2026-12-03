"""Shared deal digests and private, guild-scoped price subscriptions."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal
from typing import Any, Protocol, cast

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.price_watch_queries import PriceWatchQueries as Q
from bot.database.queries.price_watch_queries import Row
from bot.services.bot_config_service import get_config_service
from bot.services.gif_service import GifClient
from bot.services.price_lookup_service import PriceLookupService
from bot.services.price_source import validate_product_url
from bot.services.price_watch_service import (
    DEFAULTS,
    Notification,
    PriceWatchService,
    can_add_custom,
    decode_offer,
    describe_rule,
    encode,
    is_admin,
    notification_text,
    parse_rule,
)
from bot.utils.channel_guard import may_send_to
from bot.utils.mention_guard import neutralize_mentions
from bot.utils.price_gifs import add_price_gif
from bot.utils.price_triggers import TriggerCooldown, trigger_products
from bot.utils.price_watch import unit_price

logger = logging.getLogger(__name__)
FALLBACK_LINE = "Dneska má kofein studentskou slevu. Peněženka souhlasí."
SAFE_MENTIONS = discord.AllowedMentions.none()


class PriceTarget(Protocol):
    id: int

    async def send(self, **kwargs: Any) -> discord.Message: ...


def build_digest(notes: Iterable[Notification]) -> tuple[discord.Embed, list[Notification]]:
    embed = discord.Embed(title="Akce, které stojí za zmínku", color=0x53B37C)
    embed.description = "Další nabídky a lokalita: /prices overview"
    included: list[Notification] = []
    for note in notes:
        text = notification_text(note)[:1024]
        name = f"Nabídka #{note.product['id']}"
        if len(included) >= 8 or len(embed) + len(text) + len(name) + 240 > 5500:
            break
        embed.add_field(name=name, value=text, inline=False)
        included.append(note)
    return embed, included


def paginate_parts(parts: Iterable[str]) -> list[str]:
    """Fit message content, reserving 200 units for the navigation footer.

    Count UTF-16 units conservatively so emoji also fit. Neutralise mentions
    before measuring, because their safe replacements may be longer.
    """
    limit = 1800
    pages, current = [], ""
    current_size = 0
    for part in parts:
        part = neutralize_mentions(part)
        size = len(part.encode("utf-16-le")) // 2
        if size > limit:
            if current:
                pages.append(current)
                current, current_size = "", 0
            for char in part:
                units = 2 if ord(char) > 0xFFFF else 1
                if current_size + units > limit:
                    pages.append(current)
                    current, current_size = "", 0
                current += char
                current_size += units
            continue
        separator_size = 2 if current else 0
        if current and current_size + size + separator_size > limit:
            pages.append(current)
            current, current_size = "", 0
            separator_size = 0
        current += ("\n\n" if current else "") + part
        current_size += separator_size + size
    if current:
        pages.append(current)
    return pages or ["Žádný dostupný produkt."]


class PriceWatchCog(commands.Cog):
    """/prices commands, brand-keyword replies and the periodic price check."""

    group = app_commands.Group(
        name="prices", description="Monster, Kofola and custom price watchers", guild_only=True
    )
    # Discord honours default_permissions only on top-level groups, so the
    # admin subcommands live in a sibling group (is_admin is still enforced).
    admin_group = app_commands.Group(
        name="prices-admin",
        description="Price watcher administration",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )

    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self._service: PriceWatchService | None = None
        self._lookup_service: PriceLookupService | None = None
        # Per channel+product 10 min; one person gets at most one embed per
        # 10 min, 3 per hour and 6 per day, whatever products they name.
        self.trigger_cooldown = TriggerCooldown(
            user_seconds=600, user_hourly_limit=3, user_daily_limit=6
        )
        self._trigger_messages: dict[int, float] = {}
        self.last_check: float | None = None
        self.gifs = GifClient(
            getattr(bot.config, "klipy_api_key", "") or "",
            locale=getattr(bot.config, "klipy_locale", "cs_CZ") or "cs_CZ",
            content_filter=getattr(bot.config, "klipy_content_filter", "medium") or "medium",
        )

    @property
    def service(self) -> PriceWatchService:
        return cast(PriceWatchService, self._service)

    @service.setter
    def service(self, value: PriceWatchService | None) -> None:
        self._service = value
        self._lookup_service = None

    async def cog_load(self) -> None:
        cfg = get_config_service()
        if cfg:
            cfg.register_defaults("price_watch", DEFAULTS)
            await cfg.reload(force=True)
        self.service = PriceWatchService(
            database_service.pool,
            self.bot.config.guild_id,
            settings=lambda: cfg.section("price_watch") if cfg else {},
        )
        await self.service.setup()
        guild = discord.Object(id=self.bot.config.guild_id)
        self.bot.tree.add_command(self.group, guild=guild)
        self.bot.tree.add_command(self.admin_group, guild=guild)
        self.check_prices.start()

    async def cog_unload(self) -> None:
        self.check_prices.cancel()
        guild = discord.Object(id=self.bot.config.guild_id)
        self.bot.tree.remove_command(self.group.name, guild=guild)
        self.bot.tree.remove_command(self.admin_group.name, guild=guild)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        try:
            await self.reply_to_keywords(message)
        except Exception as exc:
            logger.warning("Price keyword handler unavailable: %s", type(exc).__name__)

    async def reply_to_keywords(self, message: discord.Message) -> bool:
        """Reply locally to a brand mention; also coordinates with AI's mention handler."""
        if (
            self._service is None
            or message.guild is None
            or message.guild.id != self.bot.config.guild_id
            or message.author.bot
            or message.webhook_id is not None
            or message.type not in {discord.MessageType.default, discord.MessageType.reply}
            or (message.content or "").lstrip().startswith(("!", "/"))
        ):
            return False
        keys = trigger_products(message.content or "")
        if not keys or not self.service.settings()["enabled"]:
            return False
        channel = message.channel
        parent_id = getattr(channel, "parent_id", None)
        if (
            not may_send_to(channel.id, self.bot.config)
            or not may_send_to(parent_id, self.bot.config)
            or getattr(channel, "archived", False)
            or getattr(channel, "locked", False)
            or message.guild.me is None
        ):
            return False
        permissions = channel.permissions_for(message.guild.me)
        if not (
            permissions.view_channel
            and permissions.embed_links
            and (permissions.send_messages_in_threads if parent_id else permissions.send_messages)
        ):
            return False
        now = time.monotonic()
        self._trigger_messages = {
            mid: expiry for mid, expiry in self._trigger_messages.items() if expiry > now
        }
        if message.id in self._trigger_messages:
            return True
        keys = self.trigger_cooldown.claim(channel.id, message.author.id, keys)
        if not keys:
            return False
        if len(self._trigger_messages) >= 1024:
            self._trigger_messages.pop(next(iter(self._trigger_messages)))
        # Reserve before the first await: both gateway listeners may see this
        # message, but only one is allowed to send or start a price lookup.
        self._trigger_messages[message.id] = now + 120
        try:
            embed, included = await self._keyword_embed(keys)
            await add_price_gif(embed, included, self.gifs)
            await channel.send(
                embed=embed,
                mention_author=False,
                allowed_mentions=SAFE_MENTIONS,
                reference=message.to_reference(fail_if_not_exists=False),
            )
        except Exception as exc:
            logger.warning("Price keyword reply failed: %s", type(exc).__name__)
        return True

    async def _keyword_embed(
        self, keys: tuple[str, ...]
    ) -> tuple[discord.Embed, list[Notification]]:
        if self._lookup_service is None:
            self._lookup_service = PriceLookupService(self.service)
        results = await asyncio.gather(
            *(self._lookup_service.lookup(key) for key in keys), return_exceptions=True
        )
        statuses = []
        notes = []
        stale = False
        for key, result in zip(keys, results, strict=True):
            title = "Monster" if key == "monster" else "Kofola"
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                stale = True
                statuses.append(f"**{title}** · přehled teď není dostupný. Zkus to za chvíli.")
                continue
            checked = (
                f"<t:{int(result.checked_at.timestamp())}:R>" if result.checked_at else "neověřeno"
            )
            if not result.available:
                stale = True
                status = f"**{title}** · Kupi teď nedostupné."
                status += (
                    f" Zobrazuji starší data; ověřeno {checked}."
                    if result.offers
                    else f" Aktuální ceny nemám ověřené. Poslední kontrola: {checked}."
                )
            else:
                status = f"**{title}** · ověřeno {checked}."
                if not result.offers:
                    status += " Teď žádné platné nabídky."
            statuses.append(status)
            # Comparable per-litre prices first; every field still states the
            # actual package price, volume and membership condition explicitly.
            offers = sorted(
                result.offers,
                key=lambda offer: (
                    unit_price(offer, "litr") or Decimal("Infinity"),
                    offer.price_czk,
                ),
            )[:3]
            for offer in offers:
                notes.append(Notification(result.product, offer, [], 0, None, "baleni"))
        embed, included = build_digest(notes)
        embed.title = (
            " + ".join("Monster" if key == "monster" else "Kofola" for key in keys) + " · ceny"
        )
        embed.set_footer(text="Na vyžádání · všechny nabídky: /prices overview")
        description = "\n".join(statuses)
        budget = 6000 - (len(embed) - len(embed.description or ""))
        embed.description = description[:budget]
        if stale:
            embed.color = discord.Color(0xD9A441)
        return embed, included

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id != self.bot.config.guild_id or not hasattr(
            interaction.user, "roles"
        ):
            await interaction.response.send_message(
                "Hlídače používej na našem Discord serveru.", ephemeral=True
            )
            return False
        return True

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        cause = getattr(error, "original", error)
        text = (
            str(cause)
            if isinstance(cause, ValueError)
            else "Hlídače teď nejsou dostupné. Zkus to za chvíli."
        )
        logger.warning(
            "Price command failed: %s (command=%s, status=%s, code=%s)",
            type(cause).__name__,
            getattr(getattr(interaction, "command", None), "qualified_name", "unknown"),
            getattr(cause, "status", None),
            getattr(cause, "code", None),
        )
        if interaction.response.is_done():
            await interaction.followup.send(neutralize_mentions(text), ephemeral=True)
        else:
            await interaction.response.send_message(neutralize_mentions(text), ephemeral=True)

    async def _product(self, interaction: discord.Interaction, product_id: int) -> Row:
        product = await Q.product(
            self.service.pool, cast(int, interaction.guild_id), interaction.user.id, product_id
        )
        if product is None:
            raise ValueError("Produkt není dostupný. Seznam: /prices overview")
        return product

    @group.command(
        name="overview", description="Current offers and last check status (only for you)"
    )
    @app_commands.rename(produkt="product", stranka="page")
    @app_commands.describe(
        produkt="Product to show (default: all)",
        stranka="Page number (default 1)",
    )
    async def prehled(
        self, interaction: discord.Interaction, produkt: int | None = None, stranka: int = 1
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        products = (
            [await self._product(interaction, produkt)]
            if produkt
            else await Q.products(
                self.service.pool, cast(int, interaction.guild_id), interaction.user.id
            )
        )
        parts = []
        for product in products:
            snapshot = await Q.get_snapshot(self.service.pool, product["id"])
            heading = f"**#{product['id']} {product['title']}**"
            if not snapshot or not snapshot["checked_at"]:
                parts.append(heading + " — čeká na první úspěšnou kontrolu.")
                continue
            stamp = int(snapshot["checked_at"].timestamp())
            parts.append(
                heading
                + f" · kontrola <t:{stamp}:R>"
                + (" · ⚠️ starší data, zdroj nedostupný" if snapshot["error"] else "")
            )
            for raw in snapshot["offers"]:
                offer = decode_offer(raw)
                note = type(
                    "Preview",
                    (),
                    {"offer": offer, "product": product, "reasons": [], "unit": "baleni"},
                )()
                parts.append(notification_text(note))
            if not snapshot["offers"]:
                parts.append("Při poslední úspěšné kontrole žádná nabídka.")
        pages = paginate_parts(parts)
        if not 1 <= stranka <= len(pages):
            raise ValueError(f"Zvol stránku 1 až {len(pages)}.")
        body = (
            pages[stranka - 1]
            + f"\n\nStrana {stranka}/{len(pages)} · další: /prices overview page:<číslo>"
        )
        await interaction.followup.send(
            neutralize_mentions(body), ephemeral=True, allowed_mentions=SAFE_MENTIONS
        )

    @group.command(
        name="watch", description="Personal DM watcher: price limit, percent drop, or both"
    )
    @app_commands.rename(produkt="product", jednotka="unit", pokles_procent="drop_percent")
    @app_commands.describe(
        produkt="Product to watch",
        limit="Max price in CZK; price OR drop is enough",
        jednotka="Price limit per package or per litre",
        pokles_procent="Drop 1-99 %; also pick a reference",
        reference="Price source the drop is measured against",
    )
    @app_commands.choices(
        jednotka=[
            app_commands.Choice(name="Per package", value="baleni"),
            app_commands.Choice(name="Per litre", value="litr"),
        ],
        reference=[
            app_commands.Choice(name="Kupi discount", value="kupi"),
            app_commands.Choice(name="Our history", value="historie"),
            app_commands.Choice(name="Both sources (either is enough)", value="oboji"),
        ],
    )
    async def hlidat(
        self,
        interaction: discord.Interaction,
        produkt: int,
        limit: float | None = None,
        jednotka: str = "baleni",
        pokles_procent: int | None = None,
        reference: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        await self._product(interaction, produkt)
        if pokles_procent is not None and reference is None:
            raise ValueError("U procentního poklesu vyber referenci: kupi, historie nebo oboji.")
        rule = parse_rule(
            {
                "price_limit": str(limit) if limit is not None else None,
                "unit": jednotka,
                "drop_percent": str(pokles_procent) if pokles_procent is not None else None,
                "reference": reference or "oboji",
            }
        )
        record = await Q.subscribe(
            self.service.pool,
            cast(int, interaction.guild_id),
            interaction.user.id,
            produkt,
            encode(rule),
        )
        await interaction.followup.send(
            f"Hlídač #{record['id']} běží. Když vyhoví cena nebo zvolené procentní pravidlo, pošlu DM. DM musíš mít povolené.",
            ephemeral=True,
        )

    @prehled.autocomplete("produkt")
    @hlidat.autocomplete("produkt")
    async def product_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        if interaction.guild_id != self.bot.config.guild_id or self.service is None:
            return []
        products = await Q.products(
            self.service.pool, cast(int, interaction.guild_id), interaction.user.id
        )
        return [
            app_commands.Choice(name=f"{p['title']} (#{p['id']})"[:100], value=p["id"])
            for p in products
            if str(current).lower() in f"{p['title']} {p['id']}".lower()
        ][:25]

    @group.command(name="mine", description="Your watchers, rules and delivery errors")
    async def moje(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        rows = await Q.subscriptions(
            self.service.pool, cast(int, interaction.guild_id), user_id=interaction.user.id
        )
        lines = [
            f"**#{r['id']} {r['title']}** — {r['rule']}"
            + (f"\nDoručení: {r['last_error']}" if r["last_error"] else "")
            for r in rows
        ]
        await interaction.followup.send(
            neutralize_mentions("\n".join(lines) or "Zatím nic nehlídáš. /prices watch")[:1900],
            ephemeral=True,
        )

    @group.command(name="cancel", description="Cancel one of your personal watchers")
    @app_commands.describe(id="Watcher ID (see /prices mine)")
    async def zrusit(self, interaction: discord.Interaction, id: int) -> None:
        await interaction.response.defer(ephemeral=True)
        removed = await Q.cancel(
            self.service.pool, cast(int, interaction.guild_id), interaction.user.id, id
        )
        await interaction.followup.send(
            "Hlídač zrušen." if removed else "Hlídač není dostupný.", ephemeral=True
        )

    @group.command(
        name="add", description="Paste a Kupi link and start watching it. Public: admin only"
    )
    @app_commands.rename(jednotka="unit", pokles_procent="drop_percent", verejne="public")
    @app_commands.describe(
        url="Direct link https://www.kupi.cz/sleva/product",
        limit="Max price in CZK; price OR drop is enough",
        jednotka="Price limit per package or per litre",
        pokles_procent="Drop 1-99 %; also pick a reference",
        reference="Price source the drop is measured against",
        verejne="Admin: shared watcher posting to general instead of personal DMs",
    )
    @app_commands.choices(
        jednotka=[
            app_commands.Choice(name="Per package", value="baleni"),
            app_commands.Choice(name="Per litre", value="litr"),
        ],
        reference=[
            app_commands.Choice(name="Kupi discount", value="kupi"),
            app_commands.Choice(name="Our history", value="historie"),
            app_commands.Choice(name="Both sources (either is enough)", value="oboji"),
        ],
    )
    async def pridat(
        self,
        interaction: discord.Interaction,
        url: str,
        limit: float | None = None,
        jednotka: str = "baleni",
        pokles_procent: int | None = None,
        reference: str | None = None,
        verejne: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        cfg = self.service.settings()
        if not can_add_custom(interaction.user, self.bot.config, cfg["allowed_role_ids"]):
            raise ValueError("Vlastní produkty mohou přidávat VIP a povolené role.")
        if verejne and not is_admin(interaction.user, self.bot.config):
            raise ValueError("Společného hlídače do generalu může přidat jen admin.")
        url = validate_product_url(url)
        if pokles_procent is not None and reference is None:
            raise ValueError("U procentního poklesu vyber referenci: kupi, historie nebo oboji.")
        rule = (
            parse_rule(
                {
                    "price_limit": str(limit) if limit is not None else None,
                    "unit": jednotka,
                    "drop_percent": str(pokles_procent) if pokles_procent is not None else None,
                    "reference": reference or "oboji",
                }
            )
            if limit is not None or pokles_procent is not None
            else None
        )
        result = await self.service.create_watch(interaction.user.id, url, rule, public=verejne)
        embed, included = build_digest(result.matches)
        embed.title = "Hlídač běží"
        destination = (
            f"společně do <#{cfg['channel_id']}>"
            if verejne
            else "osobně do DM (musíš je mít povolené)"
        )
        status = (
            f"Teď vyhovuje {len(result.matches)} z {len(result.offers)} nabídek."
            if result.offers
            else "Teď není dostupná žádná nabídka."
        )
        description = neutralize_mentions(
            f"**#{result.product['id']} {result.product['title']}** · {destination}\n"
            f"{describe_rule(result.rule)}\n\n"
            f"{status} První kontrola hotová.\n"
            f"Automatické kontroly každých {cfg['interval_hours']} h; upozornění od další kontroly."
        )[:1000]
        embed.set_footer(text=f"/prices overview product:{result.product['id']} · /prices mine")
        description_budget = 6000 - (len(embed) - len(embed.description or ""))
        embed.description = description[:description_budget]
        await add_price_gif(embed, included, self.gifs)
        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
            allowed_mentions=SAFE_MENTIONS,
        )

    @admin_group.command(name="settings", description="Shared limits, location, channel and roles")
    @app_commands.rename(
        monster_cena="monster_price",
        kofola_litr="kofola_per_litre",
        sleva_zdroje="source_discount",
        pokles_historie="history_drop",
        kanal="channel",
        interval_hodin="interval_hours",
        lokalita="location",
        zapnuto="enabled",
    )
    @app_commands.describe(
        monster_cena="Shared Monster price limit in CZK",
        kofola_litr="Shared Kofola limit in CZK per litre",
        sleva_zdroje="Minimum Kupi discount in %",
        pokles_historie="Minimum drop vs. our price history in %",
        role="Role allowed to add custom products (toggles)",
        kanal="Channel for shared notifications",
        interval_hodin="Check interval in hours",
        lokalita="Kupi location",
        zapnuto="Enable or disable the watchers",
    )
    async def nastaveni(
        self,
        interaction: discord.Interaction,
        monster_cena: float | None = None,
        kofola_litr: float | None = None,
        sleva_zdroje: int | None = None,
        pokles_historie: int | None = None,
        role: discord.Role | None = None,
        kanal: discord.TextChannel | None = None,
        interval_hodin: int | None = None,
        lokalita: str | None = None,
        zapnuto: bool | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not is_admin(interaction.user, self.bot.config):
            raise ValueError("Nastavení smí měnit jen správce.")
        cfg = get_config_service()
        if cfg is None:
            raise ValueError("Konfigurační služba není dostupná.")
        patch: dict[str, Any] = {
            key: str(value)
            for key, value in (
                ("monster_price", monster_cena),
                ("kofola_litre", kofola_litr),
                ("source_drop_percent", sleva_zdroje),
                ("history_drop_percent", pokles_historie),
            )
            if value is not None
        }
        if role:
            roles = set(self.service.settings()["allowed_role_ids"])
            if role.id in roles:
                roles.remove(role.id)
            else:
                roles.add(role.id)
            patch["allowed_role_ids"] = sorted(roles)
        if kanal:
            if kanal.guild.id != interaction.guild_id or not may_send_to(kanal.id, self.bot.config):
                raise ValueError("Do tohoto kanálu hlídač posílat nesmí.")
            patch["channel_id"] = kanal.id
        if interval_hodin is not None:
            patch["interval_hours"] = interval_hodin
        if lokalita is not None:
            patch["locality"] = lokalita
        if zapnuto is not None:
            patch["enabled"] = zapnuto
        if patch:
            PriceWatchService(
                None,
                cast(int, interaction.guild_id),
                settings=lambda: {**self.service.settings(), **patch},
            ).settings()
            if not await cfg.patch_section(
                "price_watch", patch, updated_by=str(interaction.user.id)
            ):
                raise ValueError("Nastavení se nepodařilo uložit.")
        values = self.service.settings()
        await interaction.followup.send(
            f"Kontrola každých {values['interval_hours']} h, lokalita Kupi {values['locality']}. Monster ≤{values['monster_price']} Kč, Kofola ≤{values['kofola_litre']} Kč/l, nebo sleva zdroje ≥{values['source_drop_percent']} %, nebo vlastní pokles ≥{values['history_drop_percent']} %. Stav: {values['enabled']}.",
            ephemeral=True,
        )

    @admin_group.command(name="share", description="Publish a custom product with approved rules")
    @app_commands.rename(produkt="product", verejne="public", cena="price", jednotka="unit")
    @app_commands.describe(
        produkt="Product ID",
        verejne="Share the product publicly",
        cena="Price limit in CZK",
        jednotka="Price limit per package or per litre",
    )
    @app_commands.choices(
        jednotka=[
            app_commands.Choice(name="Per package", value="baleni"),
            app_commands.Choice(name="Per litre", value="litr"),
        ],
    )
    async def sdilet(
        self,
        interaction: discord.Interaction,
        produkt: int,
        verejne: bool,
        cena: float | None = None,
        jednotka: str = "baleni",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not is_admin(interaction.user, self.bot.config):
            raise ValueError("Sdílení smí měnit jen správce.")
        cfg = self.service.settings()
        rule = parse_rule(
            {
                "price_limit": str(cena) if cena is not None else None,
                "unit": jednotka,
                "kupi_drop_percent": cfg["source_drop_percent"],
                "history_drop_percent": cfg["history_drop_percent"],
            }
        )
        product = await Q.promote(
            self.service.pool, cast(int, interaction.guild_id), produkt, verejne, encode(rule)
        )
        if not product:
            raise ValueError("Produkt neexistuje.")
        await interaction.followup.send("Veřejné sdílení produktu upraveno.", ephemeral=True)

    @admin_group.command(name="delivery", description="Uncertain deliveries awaiting manual review")
    async def doruceni(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not is_admin(interaction.user, self.bot.config):
            raise ValueError("Přehled doručení smí číst jen správce.")
        records = await Q.uncertain(self.service.pool, cast(int, interaction.guild_id))
        text = "\n".join(
            f"#{r['id']} · kanál {r['payload']['channel_id']} · {r['error'] or 'ruční ověření'}"
            for r in records
        )
        await interaction.followup.send(text[:1800] or "Žádná nejistá doručení.", ephemeral=True)

    async def _target(self, recipient_id: int) -> PriceTarget:
        guild = self.bot.get_guild(self.bot.config.guild_id)
        if guild is None:
            raise RuntimeError("Guild unavailable")
        if recipient_id:
            member = guild.get_member(recipient_id) or await guild.fetch_member(recipient_id)
            return await member.create_dm()
        channel_id = self.service.settings()["channel_id"]
        if not may_send_to(channel_id, self.bot.config):
            raise RuntimeError("Forbidden price channel")
        channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
        return channel

    async def _quip(self) -> str:
        try:
            from bot.utils.ai_helper import get_ai_service

            ai = get_ai_service()
            if ai:
                text = await ai.quick_prompt(
                    "Jedna krátká suchá hláška ke slevám na nápoje pro studentský Discord. Bez cen, procent, obchodů, zmínek, roleplay a emoji. Max 140 znaků.",
                    max_tokens=512,
                    purpose="deal_line",
                )
                text = neutralize_mentions(text).strip()
                if text:
                    return text[:140]
        except Exception:
            pass
        return FALLBACK_LINE

    async def deliver(self, notes: Iterable[Notification]) -> None:
        groups: dict[int, list[Notification]] = defaultdict(list)
        for note in notes:
            groups[note.recipient_id].append(note)
        for recipient_id, candidates in groups.items():
            try:
                target = await self._target(recipient_id)
            except Exception as exc:
                for note in candidates:
                    if note.subscription_id:
                        await Q.delivery_error(
                            self.service.pool,
                            note.subscription_id,
                            f"DM/členství není dostupné ({type(exc).__name__}).",
                        )
                continue
            # Limit before claiming: omitted offers must remain eligible.
            claimed: list[tuple[Notification, Row]] = []
            for note in candidates:
                _, prospective = build_digest([n for n, _ in claimed] + [note])
                if len(prospective) != len(claimed) + 1:
                    continue
                claim = await self.service.claim(note, target.id)
                if claim:
                    claimed.append((note, claim))
                if len(claimed) == 8:
                    break
            if not claimed:
                continue
            embed, _ = build_digest([n for n, _ in claimed])
            embed.set_footer(text=" ".join(f"cw:{r['id']}" for _, r in claimed))
            await add_price_gif(embed, [n for n, _ in claimed], self.gifs)
            try:
                line = (
                    await self._quip()
                    if not recipient_id
                    else "Hlídač našel nabídku podle tvých pravidel."
                )
                message = await target.send(
                    content=line, embed=embed, allowed_mentions=SAFE_MENTIONS
                )
            except Exception as exc:
                safe_failure = isinstance(exc, (discord.Forbidden, discord.NotFound))
                for note, claim in claimed:
                    await Q.finish(
                        self.service.pool,
                        claim["id"],
                        "failed" if safe_failure else "uncertain",
                        error=type(exc).__name__,
                    )
                    if note.subscription_id:
                        await Q.delivery_error(
                            self.service.pool,
                            note.subscription_id,
                            "DM se nepodařilo potvrdit. Zkontroluj povolení zpráv.",
                        )
                continue
            for note, claim in claimed:
                await Q.finish(self.service.pool, claim["id"], "sent", message_id=message.id)
                if note.subscription_id:
                    await Q.delivery_error(self.service.pool, note.subscription_id, None)

    async def recover_uncertain(self) -> None:
        for record in await Q.uncertain(self.service.pool, self.bot.config.guild_id):
            found = False
            try:
                channel_id = int(record["payload"]["channel_id"])
                channel = self.bot.get_channel(channel_id) or await self.bot.fetch_channel(
                    channel_id
                )
                async for message in channel.history(limit=30, after=record["claimed_at"]):
                    if message.author.id != self.bot.user.id:
                        continue
                    if any(
                        f"cw:{record['id']}" in (emb.footer.text or "").split()
                        for emb in message.embeds
                    ):
                        await Q.finish(
                            self.service.pool, record["id"], "sent", message_id=message.id
                        )
                        found = True
                        break
            except Exception:
                # Unknown is not failed: leave for review rather than duplicating.
                logger.warning("Price delivery needs admin review: id=%s", record["id"])
            if not found:
                await Q.reviewed(
                    self.service.pool,
                    record["id"],
                    "Doručení nelze potvrdit; ruční ověření přes /prices-admin delivery.",
                )
                logger.warning(
                    "Unconfirmed price delivery: id=%s; /prices-admin delivery", record["id"]
                )

    @tasks.loop(minutes=5)
    async def check_prices(self) -> None:
        try:
            await self.recover_uncertain()
            cfg = self.service.settings()
            if (
                self.last_check is not None
                and time.monotonic() - self.last_check < int(cfg["interval_hours"]) * 3600
            ):
                return
            self.last_check = time.monotonic()
            await self.deliver(await self.service.refresh())
        except Exception as exc:
            logger.warning("Price-watch tick failed: %s", type(exc).__name__)

    @check_prices.before_loop
    async def before_prices(self) -> None:
        await self.bot.wait_until_ready()
