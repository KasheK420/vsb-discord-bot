"""Item shop: listing, atomic purchases and admin item management."""

from __future__ import annotations

import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.shop_queries import (
    InsufficientPoints,
    InsufficientStock,
    ItemNotFound,
    ShopQueries,
)
from bot.services.logging_service import LogLevel

logger = logging.getLogger(__name__)


class ShopCog(commands.Cog):
    """Simple shop: /shop list, /shop buy (deducts points), announces to a channel with @ADMIN."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        self.announce_id = getattr(bot.config, "shop_announce_channel_id", 0)
        self.admin_role_id = getattr(bot.config, "admin_role_id", 0)

    async def cog_load(self):
        await ShopQueries.ensure_schema(database_service.pool)
        try:
            guild_obj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.group, guild=guild_obj)
            self.bot.tree.add_command(self.admin_group, guild=guild_obj)
            # central sync handled once in main._sync_app_commands (avoids startup rate-limit)
        except Exception as e:
            logger.warning(f"Shop group sync: {e}")

    group = app_commands.Group(name="shop", description="Item shop")
    admin_group = app_commands.Group(
        name="shop-admin",
        description="Item shop management (admin)",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )

    @group.command(name="list", description="List items in the shop")
    async def shop_list(self, itx: Interaction):
        await itx.response.defer(ephemeral=True)
        items = await ShopQueries.list_items(database_service.pool)
        if not items:
            return await itx.followup.send("Žádné položky zatím nejsou.", ephemeral=True)
        lines = []
        for it in items:
            lines.append(
                f"**#{it['id']}** — {it['name']} • **{it['price']} bodů** • skladem: {it['stock']}\n{(it['description'] or '')}"
            )
        await itx.followup.send("\n\n".join(lines)[:1950], ephemeral=True)

    @group.command(name="buy", description="Buy an item")
    @app_commands.describe(item_id="Item ID (see /shop list)", qty="Quantity (default 1)")
    async def shop_buy(self, itx: Interaction, item_id: int, qty: int = 1):
        await itx.response.defer(ephemeral=True)
        if qty <= 0:
            return await itx.followup.send("Množství musí být kladné.", ephemeral=True)

        # One atomic step: payment and order are in one transaction inside
        # ShopQueries.purchase. So there is no refund here - if anything fails, the
        # transaction rolls back and the points are never deducted. (The
        # compensating refund used to be a trap: if the purchase failed due to a DB
        # outage, the refund failed too.)
        try:
            order = await ShopQueries.purchase(
                database_service.pool,
                itx.user.id,
                item_id,
                qty,
                meta=f"shop:buy:item#{item_id}x{qty}",
            )
        except ItemNotFound:
            return await itx.followup.send("Položka nenalezena.", ephemeral=True)
        except InsufficientStock:
            return await itx.followup.send("Nedostatečná zásoba.", ephemeral=True)
        except InsufficientPoints:
            return await itx.followup.send("Nedostatek bodů.", ephemeral=True)
        except Exception:
            logger.exception(
                "Shop purchase failed (user=%s item=%s qty=%s)", itx.user.id, item_id, qty
            )
            return await itx.followup.send(
                "Objednávka se nezdařila, žádné body ti nebyly strženy. Zkus to prosím znovu.",
                ephemeral=True,
            )

        item = order["item"]
        total = order["total"]
        await itx.followup.send(
            f"✅ Objednávka **#{order['order_id']}** — {item['name']} ×{qty} • zaplaceno **{total}** bodů.\n"
            f"Zůstatek: **{order['points_left']}** bodů. Administrátoři budou informováni.",
            ephemeral=True,
        )

        # Announce to channel (guild-only; ignore in DMs)
        ch = (
            itx.guild.get_channel(self.announce_id)
            if (self.announce_id and itx.guild is not None)
            else None
        )
        if isinstance(ch, discord.TextChannel):
            admin_ping = f"<@&{self.admin_role_id}>" if self.admin_role_id else "@admin"
            emb = discord.Embed(
                title="🛒 Nová objednávka",
                description=f"{itx.user.mention} objednal/a **{item['name']}** ×{qty}",
                color=discord.Color.blurple(),
            )
            emb.add_field(name="Cena", value=f"{total} bodů", inline=True)
            emb.add_field(name="Objednávka", value=f"#{order['order_id']}", inline=True)
            # The role ping must be explicit, not inferred: since 2026-08-03 the bot
            # disables role mentions by default (bot/utils/mention_guard.py), so
            # without this the order would reach admins without a notification and
            # nobody would notice - the message would arrive, it just would not ping.
            await ch.send(
                content=admin_ping,
                embed=emb,
                allowed_mentions=discord.AllowedMentions(roles=True),
            )

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Shop",
                title="Order placed",
                description=f"user={itx.user} item#{item_id} qty={qty} price={total}",
                level=LogLevel.SUCCESS,
            )

    # --- Admin helper to add items ---
    @admin_group.command(name="add", description="Add an item to the shop")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(
        name="Item name", price="Price in points", stock="Stock quantity", description="Description"
    )
    async def shop_add(
        self, itx: Interaction, name: str, price: int, stock: int, description: str = ""
    ):
        await itx.response.defer(ephemeral=True)
        if price < 0 or stock < 0:
            return await itx.followup.send("Cena/stock nemůže být záporný.", ephemeral=True)
        item_id = await ShopQueries.add_item(
            database_service.pool, name, price, stock, description or None
        )
        await itx.followup.send(
            f"✅ Přidáno **#{item_id}** — {name} • {price} bodů (skladem {stock})", ephemeral=True
        )
