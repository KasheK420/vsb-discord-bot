"""
bot/cogs/help_center_cog.py
Help-center forum auto-answers from the knowledge base, plus /kb and /kb-admin commands.
"""

import asyncio
import logging

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.database.database_service import get_database_service
from bot.database.queries.kb_queries import KBQueries
from bot.services.kb_service import KBService
from bot.services.logging_service import LogLevel
from bot.utils.ai_helper import get_ai_service

logger = logging.getLogger(__name__)

# Unified embed palette (a convention shared across cogs).
CLR_INFO = 0x3498DB


def _ellipsis(s: str, n: int = 350) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


# Friendly Czech fallback used when the KB has no relevant article. We still
# acknowledge the student instead of staying silent, and nudge them toward
# human help.
EMPTY_KB_REPLY = (
    "Ahoj! 👋 Na tohle zatím nemám v databázi konkrétní odpověď, "
    "ale neboj – někdo z moderátorů nebo komunity se ti tu určitě ozve. "
    "Než se tak stane, zkus prosím popsat problém co nejkonkrétněji "
    "(předmět, krok, chybová hláška), ať ti můžeme pomoct rychleji. 🙂"
)


class HelpCenterCog(commands.Cog):
    """
    Auto-answers in a forum channel (help-center) by searching a local KB and asking AI to compose a reply.
    Admins can add/search KB via slash commands.
    """

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.forum_channel_id: int | None = getattr(
            self.bot.config, "help_center_forum_channel_id", None
        )
        self.embed_logger = getattr(self.bot, "embed_logger", None)

        # Services (lazy)
        self.kb: KBService | None = None

    async def _ensure_services(self):
        if self.kb is None:
            db = get_database_service()
            if db.pool is None:
                # DB not ready yet — stay graceful, retry on next call.
                return
            self.kb = KBService(db.pool)
            # Bootstrap the KB schema once. KBService itself does not create
            # tables; without this the very first /kb call or forum thread would
            # crash on a missing relation. ensure_schema is idempotent.
            try:
                await KBQueries.ensure_schema(db.pool)
            except Exception as e:
                logger.warning("KB ensure_schema failed (will retry later): %s", e)

    # ----- utilities -----

    def _is_help_center_forum(self, channel: discord.abc.GuildChannel) -> bool:
        return (
            isinstance(channel, discord.ForumChannel)
            and self.forum_channel_id
            and int(channel.id) == int(self.forum_channel_id)
        )

    async def _post_ai_reply(self, thread: discord.Thread, opener_message: discord.Message):
        """Search KB + compose public counselor reply and post it to the thread."""
        await self._ensure_services()
        if not self.kb:
            return

        # prevent double replies on restarts / duplicate events
        if await self.kb.was_replied(thread.id):
            return

        query_text = opener_message.content or ""
        if not query_text.strip():
            return

        # Search KB
        results = await self.kb.search(query_text, limit=3)
        if not results:
            # Nothing relevant found. Instead of staying silent, post a friendly
            # acknowledgement once so the student knows the thread was seen, then
            # mark the thread replied so we don't spam it again.
            try:
                await thread.send(EMPTY_KB_REPLY, allowed_mentions=discord.AllowedMentions.none())
                await self.kb.mark_replied(thread.id, 0, [])
            except discord.Forbidden:
                pass
            except Exception as e:
                logger.warning("HelpCenter empty-KB fallback failed: %s", e)
            return

        ai = get_ai_service()
        if not ai:
            # We have KB hits but no AI — post the matched articles directly so
            # the student still gets useful links/snippets.
            lines = ["Tady je pár věcí z databáze, které by mohly pomoct:\n"]
            for r in results:
                line = f"• **{r['title']}**"
                if r.get("url"):
                    line += f" → {r['url']}"
                if r.get("snippet"):
                    line += f"\n  {_ellipsis(r['snippet'], 200)}"
                lines.append(line)
            try:
                msg = await thread.send(
                    "\n".join(lines)[:1900],
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                await self.kb.mark_replied(thread.id, msg.id, [r["id"] for r in results])
            except Exception as e:
                logger.warning("HelpCenter no-AI KB reply failed: %s", e)
            return

        # Build facts bloc for model
        bullet_lines = []
        kb_ids: list[int] = []
        for r in results:
            kb_ids.append(r["id"])
            line = f"- {r['title']}"
            if r.get("url"):
                line += f" → {r['url']}"
            if r.get("snippet"):
                line += f"\n  {_ellipsis(r['snippet'], 220)}"
            bullet_lines.append(line)

        facts = "\n".join(bullet_lines)

        # Compose counselor-style answer (Czech – VŠB community)
        system_prompt = (
            "Jsi přátelský asistent studentské poradny pro studenty VŠB-TUO. "
            "Odpovídej ČESKY, stručně (4–8 vět), prakticky a vlídně. "
            "Vycházej VÝHRADNĚ z poskytnutých faktů z databáze znalostí (KB) níže. "
            "Nikdy si nevymýšlej odkazy ani fakta – pokud něco v KB není, řekni to "
            "a navrhni další krok (např. kontaktovat moderátory nebo studijní oddělení). "
            "Pokud KB obsahuje odkazy, uveď je jako markdown."
        )

        user_prompt = (
            f"Dotaz studenta:\n```{_ellipsis(query_text, 1200)}```\n\n"
            f"Relevantní fakta z databáze (KB):\n{facts}\n\n"
            "Napiš nejlepší možnou odpověď pro studenta. Začni rovnou odpovědí."
        )

        try:
            reply = await ai.generate_response(
                messages=[{"role": "user", "content": user_prompt}],
                system_prompt=system_prompt,
                max_tokens=400,
                temperature=0.4,
                purpose="grounded_answer",
                user_id=str(thread.owner_id) if thread.owner_id else None,
            )
            text = reply["content"]
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="HelpCenter",
                    error=e,
                    context=f"AI compose failed for thread {thread.id}",
                )
            return

        # Post publicly to thread + mark replied + feedback buttons
        view = discord.ui.View(timeout=1800)

        class HelpfulBtn(discord.ui.Button):
            def __init__(self, parent: "HelpCenterCog", helpful: bool):
                super().__init__(
                    style=discord.ButtonStyle.success if helpful else discord.ButtonStyle.secondary,
                    label="Pomohlo ✅" if helpful else "Nepomohlo ❌",
                    row=0,
                )
                self.parent = parent
                self.helpful = helpful

            async def callback(self, interaction: discord.Interaction):
                await self.parent._ensure_services()
                if self.parent.kb:
                    await self.parent.kb.record_feedback(
                        thread.id, self.helpful, interaction.user.id
                    )
                await interaction.response.send_message(
                    (
                        "Díky za zpětnou vazbu! 🙏"
                        if self.helpful
                        else "Díky — pokusíme se odpověď zlepšit."
                    ),
                    ephemeral=True,
                )

        view.add_item(HelpfulBtn(self, True))
        view.add_item(HelpfulBtn(self, False))

        try:
            msg = await thread.send(
                text[:1900], view=view, allowed_mentions=discord.AllowedMentions.none()
            )
            await self.kb.mark_replied(thread.id, msg.id, kb_ids)

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="HelpCenter",
                    title="Auto Answer Posted",
                    description=f"Posted AI answer in {thread.mention}",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Thread": thread.name,
                        "KB Matches": "\n".join([f"- {r['title']}" for r in results]),
                        "Message ID": str(msg.id),
                    },
                )
        except discord.Forbidden as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="HelpCenter",
                    error=e,
                    context=f"No permission to post in thread {thread.id}",
                )
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="HelpCenter",
                    error=e,
                    context=f"Failed to post in thread {thread.id}",
                )

    # ----- events -----

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread):
        """When a new forum thread is created in help-center, read the opener and auto-answer."""
        try:
            if not self._is_help_center_forum(thread.parent):
                return
            # Wait until the thread's starter message is available
            await asyncio.sleep(0.7)
            starter = await thread.fetch_message(thread.id)
            if starter and starter.type == discord.MessageType.thread_starter_message:
                # The actual user message is the first message after the starter; fetch history
                async for m in thread.history(limit=1, oldest_first=True):
                    if m.author.bot:
                        continue
                    await self._post_ai_reply(thread, m)
                    break
            else:
                # Fallback: try first human message
                async for m in thread.history(limit=3, oldest_first=True):
                    if m.author.bot:
                        continue
                    await self._post_ai_reply(thread, m)
                    break
        except Exception as e:
            logger.exception("on_thread_create error: %s", e)
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="HelpCenter",
                    error=e,
                    context="on_thread_create pipeline failed",
                )

    # ----- slash commands (admin) -----

    group = app_commands.Group(name="kb", description="Knowledge base")
    # Discord honours default_permissions only on top-level commands/groups, so
    # staff-only subcommands live in their own group instead of under /kb.
    admin_group = app_commands.Group(
        name="kb-admin",
        description="Knowledge base management (admin)",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )

    @admin_group.command(name="add", description="Add or update a KB article")
    @app_commands.describe(
        title="Title of the article",
        url="Optional source URL",
        category="Optional category",
        tags="Optional comma-separated tags",
        body="Article body (plain text)",
        article_id="If set, updates existing article",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def kb_add(
        self,
        interaction: Interaction,
        title: str,
        body: str,
        url: str | None = None,
        category: str | None = None,
        tags: str | None = None,
        article_id: int | None = None,
    ):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_services()
        if not self.kb:
            return await interaction.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()]
        art_id = await self.kb.upsert_article(
            title=title, body=body, url=url, category=category, tags=tag_list, article_id=article_id
        )
        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="HelpCenter",
                title="KB Article Upserted",
                description=f"By <@{interaction.user.id}>",
                level=LogLevel.SUCCESS,
                fields={
                    "ID": str(art_id),
                    "Title": title,
                    "Category": category or "n/a",
                    "Tags": ", ".join(tag_list) or "n/a",
                    "URL": url or "n/a",
                },
            )
        await interaction.followup.send(f"✅ KB článek uložen (id `{art_id}`).", ephemeral=True)

    @admin_group.command(
        name="search", description="Search KB manually (test what the bot would find)"
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(query="What to search for", limit="How many results")
    async def kb_search(self, interaction: Interaction, query: str, limit: int | None = 5):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_services()
        if not self.kb:
            return await interaction.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        hits = await self.kb.search(query, limit=limit or 5)
        if not hits:
            return await interaction.followup.send("Žádné výsledky v KB.", ephemeral=True)

        lines = []
        for h in hits:
            line = f"• **{h['title']}**"
            if h["url"]:
                line += f" → {h['url']}"
            line += f"\n  {_ellipsis(h['snippet'], 180)}"
            lines.append(line)
        await interaction.followup.send("\n".join(lines)[:1950], ephemeral=True)

    @group.command(name="faq", description="Quickly look up an answer in the knowledge base")
    @app_commands.describe(query="What do you want to ask?")
    async def kb_faq(self, interaction: Interaction, query: str):
        """Public-friendly FAQ lookup usable by anyone (ephemeral)."""
        await interaction.response.defer(ephemeral=True)
        await self._ensure_services()
        if not self.kb:
            return await interaction.followup.send(
                "⚠️ Databáze je teď nedostupná, zkus to prosím za chvíli.", ephemeral=True
            )
        hits = await self.kb.search(query, limit=3)
        if not hits:
            return await interaction.followup.send(
                "K tomuhle zatím nic v databázi nemám. Zkus to popsat jinak, "
                "nebo se zeptej v help-center fóru. 🙂",
                ephemeral=True,
            )
        emb = discord.Embed(
            title="📚 Co jsem našel v databázi",
            color=CLR_INFO,
            timestamp=discord.utils.utcnow(),
        )
        for h in hits:
            value = _ellipsis(h.get("snippet") or "", 220)
            if h.get("url"):
                value += f"\n🔗 {h['url']}"
            emb.add_field(name=f"📄 {h['title']}", value=value or "—", inline=False)
        emb.set_footer(text="VŠB Discord • Help Center")
        await interaction.followup.send(
            embed=emb, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    @admin_group.command(name="status", description="Show Help Center config status")
    @app_commands.checks.has_permissions(administrator=True)
    async def kb_status(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        await self._ensure_services()
        ch = self.bot.get_channel(self.forum_channel_id) if self.forum_channel_id else None
        await interaction.followup.send(
            f"Fórum: {ch.mention if ch else self.forum_channel_id}\n"
            f"KB připravena: {'ano' if self.kb else 'ne'}",
            ephemeral=True,
        )

    # Both groups are class-level, so add_cog registers them globally and
    # main._sync_app_commands copies them into the guild scope. A manual
    # tree.add_command here (especially a global fallback) would collide with
    # that auto-registration and raise CommandAlreadyRegistered.
