"""AI cog: /ai commands, context menus, mention replies, GIF/web intents and AI admin tools."""

import contextlib
import logging
import random
from typing import Any, ClassVar

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from bot.services.ai_service import BudgetExceededError, RateLimitError
from bot.services.bot_config_service import get_config_service
from bot.services.gif_service import GifClient
from bot.services.search_service import search_web
from bot.utils import ai_channels
from bot.utils.ai_helper import (
    ask_ai,
    explain_concept,
    get_ai_config,
    get_ai_model_registry,
    get_ai_service,
    improve_text,
    set_ai_default_model,
    smart_reply,
    translate_message,
)
from bot.utils.channel_guard import may_send_to, refuse_and_log
from bot.utils.degeneral_language import resolve_degeneral_language
from bot.utils.degeneral_persona import SpontaneousPolicy, is_degeneral_scope, is_sensitive_text
from bot.utils.price_triggers import trigger_products

from ..services.logging_service import LogLevel

logger = logging.getLogger(__name__)


def _can_use_opus(member: Any, config: Any) -> bool:
    """Use live member roles at each invocation; role IDs of zero grant nothing."""
    permissions = getattr(member, "guild_permissions", None)
    if permissions and (permissions.administrator or permissions.manage_guild):
        return True
    allowed = {
        int(getattr(config, name, 0) or 0)
        for name in ("vip_role_id", "admin_role_id", "developer_role_id")
    }
    allowed.discard(0)
    return bool(allowed & {int(role.id) for role in getattr(member, "roles", [])})


# Keywords that mark a message as "serious"/informational (no goofy persona).
_SERIOUS_KEYWORDS = (
    "```",
    "traceback",
    "exception",
    "error",
    "docker",
    "sql",
    "python",
    "java",
    "javascript",
    "stack",
    "git",
    "linux",
    "kernel",
    "compile",
    "segfault",
    # VSB/academic-serious context
    "zkouška",
    "zkouska",
    "zápočet",
    "zapocet",
    "termín",
    "termin",
    "studijní",
    "studijni",
    "přihláška",
    "prihlaska",
    "stipendium",
    "děkanát",
    "dekanat",
    "edison",
    "index",
    "rozvrh",
    "kredit",
    "bakalář",
    "bakalar",
    "diplomka",
    "diplomová",
    "deadline",
    "exam",
    "thesis",
    "enrollment",
    # Sensitive questions always get a plain, helpful answer, including when
    # the author explicitly selected a humorous style earlier.
    "zdrav",
    "úzkost",
    "uzkost",
    "depres",
    "sebepoško",
    "sebeposko",
    "ublíži",
    "ublizi",
    "sebevra",
    "suicid",
    "overdose",
    "předávkov",
    "predavkov",
    "závislos",
    "zavislos",
    "panick",
    "panic attack",
    "šikan",
    "sikan",
    "znásil",
    "znasil",
    "sexuální násilí",
    "sexualni nasili",
    "úmrt",
    "umrt",
    "umřel",
    "umrel",
    "zemř",
    "zemr",
    "rakovin",
    "nemoc",
    "lékař",
    "lekar",
    "drog",
    "pervitin",
    "heroin",
    "kokain",
    "piko",
    "mdma",
    "joint",
)

# Cheap heuristic gate: only run the (paid) intent classifier when the message
# contains one of these trigger words. Anything else goes straight to normal
# chat with no extra AI call. Matched as substrings on the lowercased text.
# Words worth spending one cheap AI call on intent recognition. The gate is
# deliberately **wider than a list of exact phrases**: letting an extra message
# through costs a fraction of a cent (classification runs on the cheapest
# helper model), while not letting it through means the
# person simply gets no GIF and thinks it does not work.
#
# Widened 2026-08-03: the original list required the literal word "gif", so
# "pošli něco vtipnýho", "meme prosím" and "hoď sem nějakou reakci" never
# reached intent recognition. The bot could do GIFs all along; almost nobody
# managed to ask it for one.
_INTENT_TRIGGERS = (
    # GIF / image, Czech
    "gif",
    "meme",
    "mem ",
    "memečko",
    "memecko",
    "obrázek",
    "obrazek",
    "obrázky",
    "obrazky",
    "animace",
    "animaci",
    "reakce",
    "reakci",
    "vtipn",  # matches vtipný/vtipnou/vtipnýho/vtipné
    "srandovn",
    "sranda",
    "nálepka",
    "nalepka",
    # GIF / image, English
    "sticker",
    "funny",
    "picture",
    "image",
    "reaction",
    # search
    "najdi",
    "najít",
    "najit",
    "vyhledej",
    "vyhledat",
    "hledej",
    "search",
    "co je",
    "kdo je",
    "co znamená",
    "co znamena",
)


def _limit_message(ai_service, user_id: str) -> str:
    """Message for an exhausted personal limit, in Czech and with a concrete time.

    "Try again later" is useless: people cannot tell if it means a minute or a
    day, so they keep retrying. The windows are sliding, so the exact time can
    be computed.
    """
    try:
        za = ai_service.seconds_until_slot_free(str(user_id))
    except Exception:
        za = 0
    if za >= 3600:
        kdy = f"za {round(za / 3600)} h"
    elif za >= 60:
        kdy = f"za {round(za / 60)} min"
    elif za > 0:
        kdy = "za chvilku"
    else:
        kdy = "za chvíli"
    return (
        f"⏳ Vyčerpal jsi svůj limit AI dotazů. Zkus to prosím **{kdy}**.\n"
        f"*You have used up your AI quota — try again in {kdy}.*"
    )


def _has_intent_trigger(text: str) -> bool:
    """True if the message contains a search/gif trigger word (cheap pre-gate)."""
    t = (text or "").lower()
    return any(kw in t for kw in _INTENT_TRIGGERS)


# Words a real question typically starts with (CZ/SK + EN). Used to keep the
# random-GIF easter egg away from substantive questions — those always deserve
# a real AI answer, the GIF fun stays for casual chatter.
_QUESTION_STARTERS = (
    "jak",
    "co",
    "kdo",
    "kde",
    "kdy",
    "proč",
    "proc",
    "jaký",
    "jaky",
    "jaká",
    "jaka",
    "jaké",
    "jake",
    "který",
    "ktery",
    "která",
    "ktera",
    "které",
    "ktere",
    "kolik",
    "můžeš",
    "muzes",
    "umíš",
    "umis",
    "víš",
    "vis",
    "ako",
    "prečo",
    "preco",
    "what",
    "how",
    "why",
    "where",
    "when",
    "who",
    "which",
    "can",
    "could",
    "is",
    "are",
    "do",
    "does",
)


def _looks_like_question(text: str) -> bool:
    """True if the message looks like a real question ('?', or starts with an
    interrogative) — such messages must get a real answer, never a random GIF."""
    t = (text or "").strip().lower()
    if not t:
        return False
    if "?" in t:
        return True
    first = t.split(None, 1)[0]
    return first in _QUESTION_STARTERS


def _display_name(user: Any) -> str:
    name = getattr(user, "display_name", None)
    return name if isinstance(name, str) and name else "Někdo"


class WhisperView(discord.ui.View):
    """One button: answer the original question privately to its author."""

    TIMEOUT = 30

    def __init__(self, cog: "AICog", author_id: int, query: str) -> None:
        super().__init__(timeout=self.TIMEOUT)
        self.cog = cog
        self.author_id = author_id
        self.query = query[:2000]
        self.used = False

    @discord.ui.button(label="Odpověz jen mně", emoji="🤫", style=discord.ButtonStyle.primary)
    async def reveal(self, interaction: Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Tohle je odpověď pro někoho jiného. Zeptej se sám přes `/ai ask`.",
                ephemeral=True,
            )
            return
        if self.used:
            await interaction.response.send_message("Odpověď už máš výš.", ephemeral=True)
            return
        self.used = True
        self.stop()
        await self.cog.whisper_answer(interaction, self.query, delete_offer=True)


class AICog(commands.Cog):
    """AI features exposed to members and staff."""

    # Class-level slash command group. Registered automatically; central
    # guild-only sync in main._sync_app_commands (copy_global_to) scopes it
    # to the guild. AI is user-facing → no default_permissions here.
    ai = app_commands.Group(name="ai", description="VŠB AI assistant", guild_only=True)
    # Staff commands live in their own group: Discord honours default_permissions
    # only on top-level commands, so admin subcommands of /ai were visible to all.
    ai_admin = app_commands.Group(
        name="ai-admin",
        description="AI administration",
        guild_only=True,
        default_permissions=discord.Permissions(administrator=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Per guild/user, deliberately session-only. A restart clears consent
        # for roast instead of silently enabling it for someone indefinitely.
        self._reply_styles: dict[tuple[int, int], str] = {}
        # Only a language code for the one scoped room, never private message text.
        self._degeneral_language: str | None = None
        cfg = getattr(bot, "config", None)
        prefixes = (
            getattr(cfg, "command_prefix", "!"),
            "/",
            *getattr(cfg, "legacy_prefixes", []),
        )
        self._degeneral_spontaneous = SpontaneousPolicy(
            command_prefixes=tuple(dict.fromkeys(prefixes))
        )
        # just define them here; don't add to tree yet
        self.ctx_reply = app_commands.ContextMenu(name="AI: Reply", callback=self._ctx_ai_reply)
        self.ctx_reply_post = app_commands.ContextMenu(
            name="AI: Reply (post)", callback=self._ctx_ai_reply_post
        )
        # Hidden from members without the permission the callback checks anyway.
        self.ctx_reply_post.default_permissions = discord.Permissions(manage_messages=True)
        self.ctx_summarize = app_commands.ContextMenu(
            name="AI: Summarize", callback=self._ctx_ai_summarize
        )

    @property
    def embed_logger(self):
        """Get embed logger from bot"""
        return getattr(self.bot, "embed_logger", None)

    # ---- serious / persona gating helpers ----

    def _observe_degeneral_language(
        self, text: str, guild_id: int | None, channel_id: int | None
    ) -> str | None:
        if not is_degeneral_scope(
            guild_id, channel_id, getattr(getattr(self.bot, "config", None), "guild_id", 0)
        ):
            return None
        self._degeneral_language = resolve_degeneral_language(
            text, prior_language=self._degeneral_language
        )
        return self._degeneral_language

    def _reply_persona(
        self,
        service: Any,
        guild_id: int | None,
        user_id: int,
        channel_id: int | None = None,
        text: str = "",
    ) -> dict[str, str] | None:
        """Resolve only this author's explicit style; auto leaves safe rotation."""
        key = self._reply_styles.get((int(guild_id or 0), int(user_id)))
        if key == "off":
            return None
        scoped = (
            service.degeneral_persona_for(
                text,
                guild_id=guild_id,
                channel_id=channel_id,
                conversation_language=self._degeneral_language,
            )
            if is_degeneral_scope(
                guild_id, channel_id, getattr(getattr(self.bot, "config", None), "guild_id", 0)
            )
            else None
        )
        if scoped:
            return scoped
        return service.choose_persona(key) if key and key != "off" else None

    async def _room_context(self, message: discord.Message, limit: int = 12) -> list[str]:
        """Recent room lines, oldest first, including Clanker's own replies.

        Without its own lines the model cannot follow up on a joke it just
        made; other bots and empty messages are still skipped.
        """
        bot_user = getattr(self.bot, "user", None)
        lines: list[str] = []
        try:
            async for m in message.channel.history(limit=limit, before=message, oldest_first=False):
                if not m.content:
                    continue
                if bot_user is not None and m.author.id == bot_user.id:
                    lines.append(f"Clanker: {m.content[:300]}")
                elif not m.author.bot:
                    lines.append(f"{_display_name(m.author)}: {m.content[:300]}")
        except Exception:
            return []
        return list(reversed(lines))

    async def _maybe_degeneral_reply(self, message: discord.Message) -> bool:
        cfg = getattr(self.bot, "config", None)
        if cfg is None:
            return False
        if (
            message.guild is None
            or message.author.bot
            or getattr(message, "webhook_id", None) is not None
            or getattr(message, "type", discord.MessageType.default)
            not in {discord.MessageType.default, discord.MessageType.reply}
            or not getattr(cfg, "ai_reply_on_mention", True)
            or not getattr(cfg, "ai_personas_enabled", True)
            or not is_degeneral_scope(
                message.guild.id, message.channel.id, getattr(cfg, "guild_id", 0)
            )
            or self._reply_styles.get((message.guild.id, message.author.id)) == "off"
            or trigger_products(message.content or "")
        ):
            return False
        if not may_send_to(message.channel.id, cfg) or message.guild.me is None:
            return False
        permissions = message.channel.permissions_for(message.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            return False
        service = get_ai_service()
        if not service or not service.degeneral_persona_for(
            message.content or "",
            guild_id=message.guild.id,
            channel_id=message.channel.id,
            conversation_language=self._degeneral_language,
        ):
            return False
        if not self._degeneral_spontaneous.claim(message.author.id, message.content or ""):
            return False
        try:
            text = await service.quick_vsb_reply(
                user_message=f"{_display_name(message.author)}: {(message.content or '')[:1200]}",
                conversation_context=await self._room_context(message, limit=10),
                guild_id=message.guild.id,
                channel_id=message.channel.id,
                conversation_language=self._degeneral_language,
                user_id=None,
                funny=True,
                purpose="channel_banter",
                max_tokens=100,
                instruction="Nikdo tě nezavolal, jen se sám vložíš do hovoru: jedna krátká "
                "věta na poslední zprávu, ideálně s pointou navazující na konverzaci.",
            )
            # Budget/provider failure should not create unsolicited status spam.
            if text and service.active_provider != "local":
                await message.channel.send(
                    content=text[:1800],
                    reference=message.to_reference(fail_if_not_exists=False),
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception as exc:
            logger.warning("Degeneral spontaneous reply unavailable: %s", type(exc).__name__)
        return True

    # One style switch instead of the former /ai styl + /ai mode pair, which
    # people mixed up. "direct" is the persisted no-hedging mode; the others are
    # session-only reply styles.
    _STYLE_LABELS: ClassVar[dict[str, str]] = {
        "auto": "Automaticky",
        "classmate": "Spolužák",
        "dry": "Suchý humor",
        "concise": "Bez omáčky",
        "debugger": "Debug parťák",
        "roast": "Lehký roast na tvůj účet",
        "off": "Věcně, bez vtipkování",
        "direct": "Přímý (bez servítků a moralizování)",
    }

    @ai.command(
        name="style", description="Choose how the AI replies to you (no value = show current)."
    )
    @app_commands.describe(style="Reply style; most reset on bot restart, 'direct' is saved")
    @app_commands.choices(
        style=[
            app_commands.Choice(name="Automatic (natural, occasional dry humour)", value="auto"),
            app_commands.Choice(name="Classmate", value="classmate"),
            app_commands.Choice(name="Dry humour", value="dry"),
            app_commands.Choice(name="Straight to the point", value="concise"),
            app_commands.Choice(name="Debug buddy", value="debugger"),
            app_commands.Choice(name="Light roast at my expense", value="roast"),
            app_commands.Choice(name="Factual, no jokes", value="off"),
            app_commands.Choice(name="Direct (no hedging, swearing OK)", value="direct"),
        ]
    )
    async def ai_style(self, interaction: Interaction, style: str | None = None) -> None:
        key = (int(interaction.guild_id or 0), int(interaction.user.id))
        ai_service = get_ai_service()
        uid = str(interaction.user.id)
        if style is None:
            direct = bool(ai_service and await ai_service.ma_primy_rezim(uid))
            current = "direct" if direct else self._reply_styles.get(key, "auto")
            return await interaction.response.send_message(
                f"Tvůj styl: **{self._STYLE_LABELS.get(current, current)}**.\n"
                "-# Změníš přes `/ai style`.",
                ephemeral=True,
            )
        if style not in self._STYLE_LABELS:
            return await interaction.response.send_message(
                "Tenhle styl neznám. Vyber jednu z možností v `/ai style`.", ephemeral=True
            )
        self._reply_styles.pop(key, None)
        if style not in ("auto", "direct"):
            if len(self._reply_styles) >= 4096:
                self._reply_styles.pop(next(iter(self._reply_styles)))
            self._reply_styles[key] = style
        if ai_service is not None:
            await ai_service.nastav_primy_rezim(uid, style == "direct")
        note = (
            "Ukládá se natrvalo. Model má vlastní meze; když něco odmítne, nebude o tom kázat."
            if style == "direct"
            else "Platí do restartu bota."
        )
        await interaction.response.send_message(
            f"Styl: **{self._STYLE_LABELS[style]}**. {note}\n"
            "-# Vážné dotazy a informační kanály zůstávají věcné. Zpět: `/ai style auto`.",
            ephemeral=True,
        )
        logger.info("[AI] %s set reply style to %s", uid, style)

    @staticmethod
    def _looks_serious(raw: str) -> bool:
        """Broadened heuristic: technical OR academic/informational content."""
        text = (raw or "").lower()
        if len(text) > 600:
            return True
        return any(kw in text for kw in _SERIOUS_KEYWORDS)

    def _serious_channel_ids(self) -> set[int]:
        """Channel ids configured as serious/informational (best-effort from config)."""
        ids: set[int] = set()
        cfg = getattr(self.bot, "config", None)
        for attr in ("serious_channel_ids", "ai_serious_channel_ids", "info_channel_ids"):
            vals = getattr(cfg, attr, None) if cfg else None
            if vals:
                with contextlib.suppress(Exception):
                    ids.update(int(v) for v in vals)
        return ids

    def _channel_is_serious(self, channel: discord.abc.GuildChannel) -> bool:
        cid = getattr(channel, "id", None)
        if cid is None:
            return False
        return int(cid) in self._serious_channel_ids()

    async def _kb_grounding(self, text: str) -> str | None:
        """
        Optional KB grounding: search the knowledge base for up to 2 hits and
        format them as facts. Returns None if KB is unavailable/empty or errors.
        """
        if not text or not text.strip():
            return None
        try:
            from bot.database.database_service import database_service
            from bot.services.kb_service import KBService

            pool = getattr(database_service, "pool", None)
            if pool is None:
                return None
            kb = KBService(pool)
            hits = await kb.search(text, limit=3)
        except Exception:
            return None
        if not hits:
            return None
        lines = []
        for h in hits:
            line = f"- {h['title']}"
            if h.get("url"):
                line += f" → {h['url']}"
            # The whole (sectioned) article, not its first 200 characters:
            # the answer was usually further down than the intro.
            text_part = h.get("body") or h.get("snippet")
            if text_part:
                lines.append(line + f"\n  {text_part[:900]}")
            else:
                lines.append(line)
        return "\n".join(lines)

    def _build_gif_client(self) -> GifClient:
        """
        Build a GifClient (KLIPY) from config (keyless-safe). If KLIPY_API_KEY
        is not set, the client's is_enabled is False and search returns
        nothing — the caller then sends a graceful 'nothing found' message.
        """
        cfg = getattr(self.bot, "config", None)
        api_key = (getattr(cfg, "klipy_api_key", "") or "") if cfg else ""
        locale = (getattr(cfg, "klipy_locale", None) or "cs_CZ") if cfg else "cs_CZ"
        content_filter = (
            getattr(cfg, "klipy_content_filter", "medium") if cfg else "medium"
        ) or "medium"
        return GifClient(api_key, locale=locale, content_filter=content_filter)

    async def _handle_gif_intent(self, message: discord.Message, query: str) -> bool:
        """
        Search KLIPY for `query` and post the first GIF as a reply.
        Returns True if handled (GIF sent or graceful 'nothing found' message),
        False if it should fall through to normal chat.
        """
        private_room = is_degeneral_scope(
            getattr(getattr(message, "guild", None), "id", None),
            message.channel.id,
            getattr(getattr(self.bot, "config", None), "guild_id", 0),
        )
        tenor = self._build_gif_client()
        gif_url: str | None = None
        if tenor.is_enabled:
            try:
                gif_url = await tenor.best_gif(query)
            except Exception as e:
                if private_room:
                    logger.debug("Degeneral GIF search failed: %s", type(e).__name__)
                else:
                    logger.debug("Tenor search failed for %r: %s", query, e)
                gif_url = None

        ref = message.to_reference(fail_if_not_exists=False)
        if gif_url:
            try:
                await message.channel.send(
                    content=gif_url,
                    reference=ref,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="AI Commands",
                        title="GIF Reply Posted",
                        description=f"Bot posted a Tenor GIF for <@{message.author.id}>",
                        level=LogLevel.SUCCESS,
                        fields={
                            "Channel": message.channel.mention,
                            "User": f"<@{message.author.id}>",
                            **({} if private_room else {"Query": query[:100]}),
                        },
                    )
            except Exception as e:
                logger.debug(
                    "Failed to send GIF reply: %s", type(e).__name__ if private_room else e
                )
            return True

        # No GIF found (or Tenor disabled): friendly Czech message.
        with contextlib.suppress(Exception):
            await message.channel.send(
                content=f"😅 Nenašel jsem žádný GIF pro **{query[:100]}**.",
                reference=ref,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return True

    async def _handle_web_intent(self, message: discord.Message, query: str) -> bool:
        """
        Run a keyless web/info search for `query` and post an embed with the
        result. Returns True (always handled — sends a result or a graceful
        'nothing found' message).
        """
        private_room = is_degeneral_scope(
            getattr(getattr(message, "guild", None), "id", None),
            message.channel.id,
            getattr(getattr(self.bot, "config", None), "guild_id", 0),
        )
        result: dict | None = None
        try:
            result = await search_web(query)
        except Exception as e:
            if private_room:
                logger.debug("Degeneral web search failed: %s", type(e).__name__)
            else:
                logger.debug("search_web failed for %r: %s", query, e)
            result = None

        ref = message.to_reference(fail_if_not_exists=False)
        if not result or not result.get("summary"):
            with contextlib.suppress(Exception):
                await message.channel.send(
                    content=f"🔍 K dotazu **{query[:100]}** jsem nic nenašel.",
                    reference=ref,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            return True

        title = (result.get("title") or query)[:256]
        summary = (result.get("summary") or "")[:500]
        url = result.get("url") or ""

        embed = discord.Embed(
            title=title,
            description=summary,
            color=discord.Color.blue(),
        )
        if url:
            embed.url = url
            embed.add_field(name="Odkaz", value=url, inline=False)
        embed.set_footer(text="Výsledek vyhledávání")

        try:
            await message.channel.send(
                embed=embed,
                reference=ref,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="Web Search Reply Posted",
                    description=f"Bot posted a web search result for <@{message.author.id}>",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Channel": message.channel.mention,
                        **({} if private_room else {"Query": query[:100], "Result": title[:100]}),
                    },
                )
        except Exception as e:
            logger.debug(
                "Failed to send web search reply: %s", type(e).__name__ if private_room else e
            )
        return True

    async def _maybe_random_gif(self, message: discord.Message) -> bool:
        """
        Easter egg: with probability ``config.ai_random_gif_chance`` (default 5%),
        reply with a random GIF from the admin-curated pool instead of calling the
        AI model (saves tokens). Returns True iff a GIF was actually sent.

        Fully graceful: any error, an empty pool, an unavailable DB pool, or a
        failed probability roll all return False so the caller falls back to a
        normal AI reply. Probability uses plain ``random.random()`` — no crypto
        needed for a funny GIF.
        """
        try:
            chance = float(getattr(self.bot.config, "ai_random_gif_chance", 0.05))
        except Exception:
            chance = 0.05
        if chance <= 0.0:
            return False
        if random.random() >= chance:
            return False

        guild_id = getattr(message.guild, "id", None)
        if guild_id is None:
            return False

        try:
            from bot.database.database_service import database_service
            from bot.database.queries.gifpool_queries import GifPoolQueries

            gif_url = await GifPoolQueries.random(database_service.pool, guild_id)
        except Exception as e:
            logger.debug("random gif lookup failed: %s", e)
            return False

        if not gif_url:
            return False

        try:
            await message.channel.send(
                content=gif_url,
                reference=message.to_reference(fail_if_not_exists=False),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="Random GIF Reply Posted",
                    description=f"Bot posted a random pool GIF for <@{message.author.id}> (saved an AI call)",
                    level=LogLevel.INFO,
                    fields={
                        "Channel": message.channel.mention,
                        "User": f"<@{message.author.id}>",
                    },
                )
        except Exception as e:
            logger.debug("Failed to send random gif reply: %s", e)
            return False
        return True

    # ---- public-reply allowlist ----

    def _ai_channels_section(self) -> dict[str, Any]:
        cfg = get_config_service()
        return cfg.section(ai_channels.SECTION) if cfg else dict(ai_channels.DEFAULTS)

    def _public_ai_allowed(self, channel: Any) -> bool:
        return ai_channels.is_allowed(
            getattr(channel, "id", None),
            getattr(channel, "parent_id", None),
            ai_channels.allowed_ids(self._ai_channels_section()),
        )

    def _allowed_mentions_text(self) -> str:
        ids = sorted(ai_channels.allowed_ids(self._ai_channels_section()))
        return ", ".join(f"<#{cid}>" for cid in ids) or "—"

    async def _offer_whisper(self, message: discord.Message, query: str) -> None:
        """Outside the allowlist: a short self-deleting offer instead of a public answer."""
        if ai_channels.outside_mode(self._ai_channels_section()) != "whisper":
            return
        view = WhisperView(self, message.author.id, query)
        try:
            await message.reply(
                content="🤫 Odpovím jen tobě.",
                view=view,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=WhisperView.TIMEOUT,
            )
        except Exception as e:
            logger.debug("whisper offer failed: %s", e)

    async def whisper_answer(
        self, interaction: Interaction, query: str, delete_offer: bool = False
    ) -> None:
        """Answer visible only to the asker (button click on a whisper offer)."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        if delete_offer and interaction.message is not None:
            # Ephemeral followups hang on the interaction token, not on this message.
            try:
                await interaction.message.delete()
            except Exception as e:
                logger.debug("whisper offer delete failed: %s", e)
        ai_service = get_ai_service()
        if ai_service is None:
            await interaction.followup.send("AI teď není dostupná.", ephemeral=True)
            return
        uid = str(interaction.user.id)
        allowed, _ = ai_service.check_and_count_user(uid)
        if not allowed:
            await interaction.followup.send(_limit_message(ai_service, uid), ephemeral=True)
            return
        try:
            answer = await ai_service.quick_vsb_reply(
                user_message=query,
                user_id=uid,
                kb_facts=await self._kb_grounding(query),
                funny=False,
            )
        except Exception as e:
            ai_service.rollback_user_count(uid)
            logger.warning("whisper answer failed: %s", type(e).__name__)
            await interaction.followup.send(
                "AI teď nezvládla odpovědět, zkus to za chvíli.", ephemeral=True
            )
            return
        answer = answer or "Na tohle mi nic rozumného nevyšlo."
        for offset in range(0, len(answer), 1900):
            await interaction.followup.send(
                answer[offset : offset + 1900],
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def cog_load(self):
        """Called by discord.py when the cog is fully loaded."""
        cfg = get_config_service()
        if cfg:
            try:
                cfg.register_defaults(ai_channels.SECTION, ai_channels.DEFAULTS)
                await cfg.reload(force=True)
            except Exception as e:
                logger.warning("ai_channels defaults registration failed: %s", e)
        # Propagate serious-channel config into the AI service so persona gating
        # works for mention replies as well (the service-side check).
        try:
            ai_service = get_ai_service()
            if ai_service is not None:
                ids = self._serious_channel_ids()
                if ids:
                    ai_service.serious_channel_ids = set(ids)
        except Exception:
            pass

        # Register to your guild for instant availability
        try:
            gobj = discord.Object(id=self.bot.config.guild_id)
            self.bot.tree.add_command(self.ctx_reply, guild=gobj)
            self.bot.tree.add_command(self.ctx_reply_post, guild=gobj)
            self.bot.tree.add_command(self.ctx_summarize, guild=gobj)
        except Exception:
            # If guild not ready, still add global
            self.bot.tree.add_command(self.ctx_reply)
            self.bot.tree.add_command(self.ctx_reply_post)
            self.bot.tree.add_command(self.ctx_summarize)

        # Slash/context-menu sync handled once centrally in main._sync_app_commands
        # (avoids per-cog tree.sync rate-limiting that slowed startup to minutes).

    async def cog_unload(self) -> None:
        for menu in (self.ctx_reply, self.ctx_reply_post, self.ctx_summarize):
            for guild in (discord.Object(id=self.bot.config.guild_id), None):
                with contextlib.suppress(Exception):
                    self.bot.tree.remove_command(menu.name, type=menu.type, guild=guild)

    # Context menu command handlers
    async def _ctx_ai_reply_post(self, interaction: Interaction, message: discord.Message):
        """
        Generate a contextual AI reply and POST it publicly as a reply to the selected message.
        Requires 'Manage Messages' by default (see default_permissions above).
        """
        # Permission guard (extra safety in case default_permissions is bypassed)
        perms = interaction.user.guild_permissions if interaction.guild else None
        if not (perms and (perms.manage_messages or perms.administrator)):
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="Unauthorized AI Reply Attempt",
                    description=f"<@{interaction.user.id}> tried to use AI reply post without permissions",
                    level=LogLevel.WARNING,
                    fields={
                        "Command": "AI: Reply (post)",
                        "User": f"<@{interaction.user.id}>",
                        "Target Message": f"{message.id}",
                        "Reason": "Missing Manage Messages permission",
                    },
                )
            return await interaction.response.send_message(
                "❌ You need **Manage Messages** to use this.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)  # acknowledge quickly

        # A message with only an attachment or embed has no text to answer; sending
        # it to the model would be a blank request.
        if not (message.content or "").strip():
            return await interaction.followup.send(
                "Tahle zpráva neobsahuje žádný text.", ephemeral=True
            )

        # --- USAGE LIMIT GUARD ---
        ai_service = get_ai_service()
        if ai_service is None:
            return await interaction.followup.send(
                "AI teď není dostupná. Zkus to za chvíli.", ephemeral=True
            )
        allowed, counters = ai_service.check_and_count_user(str(interaction.user.id))
        if not allowed:
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Service",
                    title="User Limit Reached",
                    description=f"<@{interaction.user.id}> hit AI usage cap",
                    level=LogLevel.WARNING,
                    fields={
                        "Hour": f"{counters['hour']}/{ai_service.user_limits['per_hour']}",
                        "Day": f"{counters['day']}/{ai_service.user_limits['per_day']}",
                        "Week": f"{counters['week']}/{ai_service.user_limits['per_week']}",
                        "Command": "AI: Reply (post)",
                    },
                )
            return await interaction.followup.send(
                _limit_message(ai_service, interaction.user.id), ephemeral=True
            )

        # Build minimal conversation context (last few human messages before the target)
        history: list[str] = []
        try:
            async for m in message.channel.history(limit=5, before=message, oldest_first=False):
                if m.author.bot:
                    continue
                history.append(f"{m.author.display_name}: {m.content}")
        except Exception:
            pass
        convo = list(reversed(history))

        # Generate the reply text
        try:
            reply_text = await smart_reply(
                user_message=message.content,
                conversation_context=convo,
                bot_personality="helpful moderator bot",
                user_id=str(interaction.user.id),
            )

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="AI Public Reply Generated",
                    description=f"<@{interaction.user.id}> generated public AI reply",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Command": "AI: Reply (post)",
                        "Executed By": f"<@{interaction.user.id}>",
                        "Target Message": f"By {message.author.mention} in {message.channel.mention}",
                        "Reply Length": f"{len(reply_text)} chars",
                        "Status": "✅ Posted publicly",
                    },
                )

        except Exception as e:
            # Failed call must not burn the user's usage slot.
            ai_service.rollback_user_count(str(interaction.user.id))
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=e,
                    context=f"AI public reply failed - user: {interaction.user.id}, target: {message.id}",
                )
            return await interaction.followup.send(f"❌ AI failed: {e}", ephemeral=True)

        # The ban on writing into the trap applies here too. The context menu
        # can be invoked on any message, including one written in the honeypot.
        if refuse_and_log(
            getattr(message.channel, "id", None),
            getattr(self.bot, "config", None),
            kdo="AI: Reply (post)",
        ):
            return await interaction.followup.send(
                "🚫 Do nástražné místnosti bot nepíše — ani na vyžádání.", ephemeral=True
            )

        # Post the reply publicly, as a threaded reply to the original message
        try:
            await message.reply(
                content=reply_text[:1900],
                mention_author=False,  # avoid pinging the author automatically
                allowed_mentions=discord.AllowedMentions(
                    users=True, roles=False, everyone=False, replied_user=False
                ),
            )
            await interaction.followup.send("✅ Posted AI reply", ephemeral=True)
        except discord.Forbidden:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=Exception("Permission denied - cannot send messages"),
                    context=f"AI reply post failed - user: {interaction.user.id}, channel: {message.channel.id}",
                )
            await interaction.followup.send(
                "❌ I lack permission to send messages here.", ephemeral=True
            )
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=e,
                    context=f"AI reply post failed - user: {interaction.user.id}, channel: {message.channel.id}",
                )
            await interaction.followup.send(f"❌ Failed to post: {e}", ephemeral=True)

    @ai_admin.command(name="reset-limit", description="Reset a member's AI usage limit.")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(
        user="The user to reset limits for",
        limit_type="Which limit to reset: hourly, daily, or weekly",
    )
    @app_commands.choices(
        limit_type=[
            app_commands.Choice(name="Hourly", value="hour"),
            app_commands.Choice(name="Daily", value="day"),
            app_commands.Choice(name="Weekly", value="week"),
        ]
    )
    async def ai_reset_user_limit(
        self, interaction: Interaction, user: discord.User, limit_type: str
    ):
        await interaction.response.defer(ephemeral=True)

        ai_service = get_ai_service()
        if not ai_service:
            return await interaction.followup.send("❌ AI service not initialized.", ephemeral=True)

        # Validate limit type
        if limit_type not in ["hour", "day", "week"]:
            return await interaction.followup.send(
                "❌ Invalid limit type. Choose 'hourly', 'daily', or 'weekly'.", ephemeral=True
            )

        # Reset the specified limit
        try:
            user_id = str(user.id)
            if user_id in ai_service.user_events:
                ai_service.user_events[user_id][limit_type].clear()
                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="AI Commands",
                        title="User Limit Reset",
                        description=f"<@{interaction.user.id}> reset {limit_type} limit for <@{user_id}>",
                        level=LogLevel.SUCCESS,
                        fields={
                            "Command": "/ai reset_user_limit",
                            "Admin": f"<@{interaction.user.id}>",
                            "Target User": f"<@{user_id}>",
                            "Limit Type": limit_type.capitalize(),
                            "Status": "✅ Success",
                        },
                    )
                await interaction.followup.send(
                    f"✅ Cleared {limit_type} limit for <@{user_id}>.", ephemeral=True
                )
            else:
                await interaction.followup.send(
                    f"❌ No usage data found for <@{user_id}>.", ephemeral=True
                )
        except Exception as e:
            logger.exception(f"ai_reset_user_limit failed for user {user.id}")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=e,
                    context=f"ai_reset_user_limit failed - user: {user.id}, limit: {limit_type}",
                )
            await interaction.followup.send(f"❌ Failed to reset limit: {e}", ephemeral=True)

    @ai.command(name="ask", description="Ask the AI anything; only you see the answer by default.")
    @app_commands.rename(narocne="deep", vyjimka="budget_override")
    @app_commands.describe(
        prompt="What do you want to ask?",
        public="Post the answer in the channel (only in AI channels)",
        narocne="Deeper analysis with the strongest model (VIP and staff)",
        vyjimka="Staff only: allow over the monthly budget threshold",
    )
    async def ai_ask(
        self,
        interaction: Interaction,
        prompt: str,
        public: bool | None = False,
        narocne: bool = False,
        vyjimka: bool = False,
    ):
        # Public answers follow the same channel allowlist as mentions.
        public = bool(public) and self._public_ai_allowed(getattr(interaction, "channel", None))
        await interaction.response.defer(ephemeral=not public)

        is_admin = self._is_ai_admin(interaction.user)
        if (narocne and not _can_use_opus(interaction.user, self.bot.config)) or (
            vyjimka and not is_admin
        ):
            return await interaction.followup.send(
                "Náročná analýza je pro VIP a správce; rozpočtovou výjimku může zadat jen správce.",
                ephemeral=True,
            )

        # --- USAGE LIMIT GUARD ---
        ai_service = get_ai_service()
        if ai_service is None:
            return await interaction.followup.send(
                "AI teď není dostupná. Zkus to za chvíli.", ephemeral=True
            )
        allowed, counters = ai_service.check_and_count_user(str(interaction.user.id))
        if not allowed:
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Service",
                    title="User Limit Reached",
                    description=f"<@{interaction.user.id}> hit AI usage cap",
                    level=LogLevel.WARNING,
                    fields={
                        "Hour": f"{counters['hour']}/{ai_service.user_limits['per_hour']}",
                        "Day": f"{counters['day']}/{ai_service.user_limits['per_day']}",
                        "Week": f"{counters['week']}/{ai_service.user_limits['per_week']}",
                        "Command": "/ai ask",
                    },
                )
            return await interaction.followup.send(
                "⏳ You’ve reached your AI usage limit. Please try again later.",
                ephemeral=not public,
            )

        try:
            if is_degeneral_scope(
                getattr(interaction, "guild_id", None),
                getattr(interaction, "channel_id", None),
                getattr(getattr(self.bot, "config", None), "guild_id", 0),
            ):
                answer = await ai_service.quick_vsb_reply(
                    user_message=prompt,
                    user_id=str(interaction.user.id),
                    guild_id=interaction.guild_id,
                    channel_id=interaction.channel_id,
                    conversation_language=self._observe_degeneral_language(
                        prompt, interaction.guild_id, interaction.channel_id
                    ),
                    funny=self._reply_styles.get(
                        (int(interaction.guild_id or 0), interaction.user.id)
                    )
                    != "off",
                    max_tokens=8192 if narocne else 4096,
                    purpose="analysis" if narocne else "chat",
                    authorized_complex=narocne,
                    admin_override=vyjimka and is_admin,
                )
            else:
                # Same VŠB prompt and knowledge base as mention replies; the old
                # generic "helpful Discord assistant" prompt knew nothing local.
                answer = await ai_service.quick_vsb_reply(
                    user_message=prompt,
                    user_id=str(interaction.user.id),
                    guild_id=getattr(interaction, "guild_id", None),
                    channel_id=getattr(interaction, "channel_id", None),
                    funny=False,
                    kb_facts=await self._kb_grounding(prompt),
                    max_tokens=8192 if narocne else 4096,
                    purpose="analysis" if narocne else "chat",
                    authorized_complex=narocne,
                    admin_override=vyjimka and is_admin,
                )

            # Per-command success embed removed: the user receives the answer
            # directly, and AI activity is aggregated centrally in AIService
            # (bump + periodic flush_summary). Errors are still logged below.
            answer = answer or "Odpověď se nepodařilo dokončit. Zkus to prosím znovu."
            for offset in range(0, len(answer), 1900):
                await interaction.followup.send(
                    answer[offset : offset + 1900],
                    ephemeral=not public,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception as e:
            ai_service.rollback_user_count(str(interaction.user.id))
            private_failure = is_degeneral_scope(
                getattr(interaction, "guild_id", None),
                getattr(interaction, "channel_id", None),
                getattr(getattr(self.bot, "config", None), "guild_id", 0),
            )
            if private_failure:
                logger.warning("Degeneral ask failed: %s", type(e).__name__)
            else:
                logger.exception("ai_ask failed")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=RuntimeError(type(e).__name__) if private_failure else e,
                    context=(
                        f"ai_ask failed in closed room - user: {interaction.user.id}; prompt omitted"
                        if private_failure
                        else f"ai_ask failed - user: {interaction.user.id}, prompt: {prompt[:100]}..."
                    ),
                )
            await interaction.followup.send(
                (
                    "AI teď nezvládla odpovědět. Zkus to za chvíli."
                    if private_failure
                    else f"❌ AI failed: {e}"
                ),
                ephemeral=True,
            )

    @ai.command(name="translate", description="Translate text to a given language.")
    @app_commands.describe(
        text="Text to translate",
        to_language="Target language (e.g. 'english', 'czech', 'polish')",
        public="Post the translation publicly (default: off/ephemeral).",
    )
    async def ai_translate(
        self, interaction: Interaction, text: str, to_language: str, public: bool | None = False
    ):
        await interaction.response.defer(ephemeral=not public)

        # --- USAGE LIMIT GUARD ---
        ai_service = get_ai_service()
        if ai_service is None:
            return await interaction.followup.send(
                "AI teď není dostupná. Zkus to za chvíli.", ephemeral=True
            )
        allowed, counters = ai_service.check_and_count_user(str(interaction.user.id))
        if not allowed:
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Service",
                    title="User Limit Reached",
                    description=f"<@{interaction.user.id}> hit AI usage cap",
                    level=LogLevel.WARNING,
                    fields={
                        "Hour": f"{counters['hour']}/{ai_service.user_limits['per_hour']}",
                        "Day": f"{counters['day']}/{ai_service.user_limits['per_day']}",
                        "Week": f"{counters['week']}/{ai_service.user_limits['per_week']}",
                        "Command": "/ai translate",
                    },
                )
            return await interaction.followup.send(
                "⏳ You’ve reached your AI usage limit. Please try again later.",
                ephemeral=not public,
            )

        try:
            result = await translate_message(text, to_language, user_id=str(interaction.user.id))

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="AI Translation Completed",
                    description=f"<@{interaction.user.id}> translated text",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Command": "/ai translate",
                        "User": f"<@{interaction.user.id}>",
                        "Target Language": to_language,
                        "Original Length": f"{len(text)} chars",
                        "Translated Length": f"{len(result)} chars",
                        "Visibility": "Public" if public else "Private",
                        "Status": "✅ Success",
                    },
                )

            await interaction.followup.send(result[:1900], ephemeral=not public)
        except Exception as e:
            ai_service.rollback_user_count(str(interaction.user.id))
            logger.exception("ai_translate failed")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=e,
                    context=f"ai_translate failed - user: {interaction.user.id}, language: {to_language}",
                )
            await interaction.followup.send(f"❌ Translation failed: {e}", ephemeral=True)

    @ai.command(name="explain", description="Explain a concept briefly and clearly.")
    @app_commands.describe(
        concept="What should be explained?",
        context="Optional extra context (e.g. 'for first-year CS student')",
        public="Post publicly (default: off/ephemeral).",
    )
    async def ai_explain(
        self,
        interaction: Interaction,
        concept: str,
        context: str | None = "Discord server",
        public: bool | None = False,
    ):
        await interaction.response.defer(ephemeral=not public)

        # --- USAGE LIMIT GUARD ---
        ai_service = get_ai_service()
        if ai_service is None:
            return await interaction.followup.send(
                "AI teď není dostupná. Zkus to za chvíli.", ephemeral=True
            )
        allowed, counters = ai_service.check_and_count_user(str(interaction.user.id))
        if not allowed:
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Service",
                    title="User Limit Reached",
                    description=f"<@{interaction.user.id}> hit AI usage cap",
                    level=LogLevel.WARNING,
                    fields={
                        "Hour": f"{counters['hour']}/{ai_service.user_limits['per_hour']}",
                        "Day": f"{counters['day']}/{ai_service.user_limits['per_day']}",
                        "Week": f"{counters['week']}/{ai_service.user_limits['per_week']}",
                        "Command": "/ai explain",
                    },
                )
            return await interaction.followup.send(
                "⏳ You’ve reached your AI usage limit. Please try again later.",
                ephemeral=not public,
            )

        try:
            result = await explain_concept(
                concept, context=context or "Discord server", user_id=str(interaction.user.id)
            )

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="AI Explanation Generated",
                    description=f"<@{interaction.user.id}> requested an AI explanation",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Command": "/ai explain",
                        "User": f"<@{interaction.user.id}>",
                        "Concept": concept[:100] + ("..." if len(concept) > 100 else ""),
                        "Context": context or "Discord server",
                        "Explanation Length": f"{len(result)} chars",
                        "Visibility": "Public" if public else "Private",
                        "Status": "✅ Success",
                    },
                )

            await interaction.followup.send(result[:1900], ephemeral=not public)
        except Exception as e:
            ai_service.rollback_user_count(str(interaction.user.id))
            logger.exception("ai_explain failed")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=e,
                    context=f"ai_explain failed - user: {interaction.user.id}, concept: {concept[:50]}...",
                )
            await interaction.followup.send(f"❌ Explain failed: {e}", ephemeral=True)

    @ai.command(name="improve", description="Improve or rewrite text.")
    @app_commands.describe(
        text="Original text to improve",
        instruction="e.g. 'make it clearer and more professional'",
        public="Post publicly (default: off/ephemeral).",
    )
    async def ai_improve(
        self,
        interaction: Interaction,
        text: str,
        instruction: str | None = "make it clearer and more professional",
        public: bool | None = False,
    ):
        await interaction.response.defer(ephemeral=not public)

        # --- USAGE LIMIT GUARD ---
        ai_service = get_ai_service()
        if ai_service is None:
            return await interaction.followup.send(
                "AI teď není dostupná. Zkus to za chvíli.", ephemeral=True
            )
        allowed, counters = ai_service.check_and_count_user(str(interaction.user.id))
        if not allowed:
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Service",
                    title="User Limit Reached",
                    description=f"<@{interaction.user.id}> hit AI usage cap",
                    level=LogLevel.WARNING,
                    fields={
                        "Hour": f"{counters['hour']}/{ai_service.user_limits['per_hour']}",
                        "Day": f"{counters['day']}/{ai_service.user_limits['per_day']}",
                        "Week": f"{counters['week']}/{ai_service.user_limits['per_week']}",
                        "Command": "/ai improve",
                    },
                )
            return await interaction.followup.send(
                "⏳ You’ve reached your AI usage limit. Please try again later.",
                ephemeral=not public,
            )

        try:
            result = await improve_text(
                text,
                instruction=instruction or "make it clearer and more professional",
                user_id=str(interaction.user.id),
            )

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="AI Text Improvement",
                    description=f"<@{interaction.user.id}> improved text with AI",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Command": "/ai improve",
                        "User": f"<@{interaction.user.id}>",
                        "Original Length": f"{len(text)} chars",
                        "Improved Length": f"{len(result)} chars",
                        "Instruction": instruction or "make it clearer and more professional",
                        "Visibility": "Public" if public else "Private",
                        "Status": "✅ Success",
                    },
                )

            await interaction.followup.send(result[:1900], ephemeral=not public)
        except Exception as e:
            ai_service.rollback_user_count(str(interaction.user.id))
            logger.exception("ai_improve failed")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=e,
                    context=f"ai_improve failed - user: {interaction.user.id}, text length: {len(text)}",
                )
            await interaction.followup.send(f"❌ Improve failed: {e}", ephemeral=True)

    @ai.command(name="lang", description="Choose the language the AI replies in.")
    @app_commands.describe(language="Reply language, or auto-detect from your message")
    @app_commands.choices(
        language=[
            app_commands.Choice(name="Čeština", value="cs"),
            app_commands.Choice(name="Slovenčina", value="sk"),
            app_commands.Choice(name="Polski", value="pl"),
            app_commands.Choice(name="English", value="en"),
            app_commands.Choice(name="Auto (detect from text)", value="auto"),
        ]
    )
    async def ai_lang(self, interaction: Interaction, language: str):
        ai_service = get_ai_service()
        if not ai_service:
            return await interaction.response.send_message(
                "❌ AI služba není dostupná.", ephemeral=True
            )
        try:
            # Write-through: memory + DB so the preference survives redeploys.
            await ai_service.set_user_language_persistent(str(interaction.user.id), language)
        except Exception as e:
            return await interaction.response.send_message(
                f"❌ Nepodařilo se nastavit jazyk: {e}", ephemeral=True
            )
        labels = {
            "cs": "čeština",
            "sk": "slovenčina",
            "pl": "polski",
            "en": "English",
            "auto": "auto (detekce)",
        }
        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="AI Commands",
                title="AI Language Preference Set",
                description=f"<@{interaction.user.id}> set AI language preference",
                level=LogLevel.INFO,
                fields={"Command": "/ai lang", "Language": labels.get(language, language)},
            )
        await interaction.response.send_message(
            f"🌐 Hotovo, budu ti odpovídat: **{labels.get(language, language)}**.",
            ephemeral=True,
        )

    @ai.command(name="memory", description="Show what the AI remembers about you, or delete it.")
    @app_commands.rename(smazat="delete")
    @app_commands.describe(smazat="Delete your whole stored AI memory and conversation")
    async def ai_memory(self, interaction: Interaction, smazat: bool = False):
        """
        Memory transparency: everyone sees exactly what goes into their prompt
        and can delete it with one click. Ephemeral: it is their memory, not the
        channel's.
        """
        ai_service = get_ai_service()
        if not ai_service:
            return await interaction.response.send_message(
                "❌ AI služba není dostupná.", ephemeral=True
            )
        uid = str(interaction.user.id)
        if smazat:
            await ai_service.clear_user_memory(uid)
            # Say concretely what was removed and what was not. "Smazáno" without
            # details is a promise that cannot be verified, and the language
            # preference is the user's deliberate choice, not something the bot
            # inferred about them.
            return await interaction.response.send_message(
                "🧹 **Smazáno.**\n"
                "Zmizel dlouhodobý profil, uložená témata i rozjetá konverzace "
                "ve všech kanálech. AI o tobě začíná s čistým štítem.\n\n"
                "Zůstává jen tvoje volba jazyka (`/ai lang`), protože tu sis "
                "nastavil sám.\n"
                "*Long-term profile, saved topics and ongoing conversation are "
                "gone. Only your language choice remains.*",
                ephemeral=True,
            )
        state = await ai_service._ensure_memory_loaded(uid)
        blok = ai_service.format_user_memory(state)
        if not blok:
            return await interaction.response.send_message(
                "🗒️ Zatím si o tobě nic dlouhodobého nepamatuju. Paměť vzniká "
                "z instrukcí typu „odteď mi tykej“ a z témat, která spolu řešíme.",
                ephemeral=True,
            )
        # How many ongoing conversations are still held in short-term memory:
        # people should also see what disappears by itself within 30 minutes,
        # not just the persistent profile.
        try:
            rozjete = sum(1 for k in ai_service.chat_memory if k[0] == uid)
        except Exception:
            rozjete = 0
        navic = (
            f"\n\nK tomu si držím posledních pár zpráv z **{rozjete}** konverzací; "
            "ty vyprší samy do 30 minut."
            if rozjete
            else ""
        )
        await interaction.response.send_message(
            "🗒️ **Tohle si o tobě dlouhodobě pamatuju** (vkládá se to do každé "
            f"naší konverzace):\n>>> {blok[:1500]}{navic}\n\n"
            "Smazat všechno jde přes `/ai memory delete:True`.",
            ephemeral=True,
        )

    @ai_admin.command(
        name="memory-of",
        description="Show (or delete) what the AI remembers about a member.",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(
        user="Member whose AI memory to show",
        smazat="Delete their memory (e.g. on request)",
    )
    @app_commands.rename(smazat="delete")
    async def ai_memory_of(
        self, interaction: Interaction, user: discord.Member, smazat: bool = False
    ):
        """View another user's memory, for support and for deletion on request.

        That profile was **written by the AI** and is text about a specific
        person, not operational data. An admin can reach it through the database
        anyway, but the command makes it routine, so every look is written to
        the admin log. Not to make it harder, but to leave a trace.

        The reply is ephemeral: someone else's profile has no business sitting
        in a channel.
        """
        ai_service = get_ai_service()
        if not ai_service:
            return await interaction.response.send_message(
                "❌ AI služba není dostupná.", ephemeral=True
            )

        uid = str(user.id)

        if smazat:
            await ai_service.clear_user_memory(uid)
            await interaction.response.send_message(
                f"🧹 Paměť uživatele {user.mention} smazána — profil, témata "
                "i rozjeté konverzace.",
                ephemeral=True,
            )
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Service",
                    title="Paměť uživatele smazána (staff)",
                    description=f"<@{interaction.user.id}> smazal paměť <@{user.id}>",
                    level=LogLevel.WARNING,
                    fields={"Uživatel": f"<@{user.id}>", "Provedl": f"<@{interaction.user.id}>"},
                )
            return

        state = await ai_service._ensure_memory_loaded(uid)
        blok = ai_service.format_user_memory(state)
        try:
            rozjete = sum(1 for k in ai_service.chat_memory if k[0] == uid)
        except Exception:
            rozjete = 0

        if not blok and not rozjete:
            text = f"🗒️ O uživateli {user.mention} si AI nic nepamatuje."
        else:
            casti = [f"🗒️ **Paměť uživatele {user.mention}**"]
            if blok:
                casti.append(f">>> {blok[:1400]}")
            if rozjete:
                casti.append(f"Rozjetých konverzací v krátkodobé paměti: **{rozjete}**")
            casti.append("Smazat jde přes `/ai-admin memory-of user:… delete:True`.")
            text = "\n".join(casti)

        await interaction.response.send_message(text, ephemeral=True)

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="AI Service",
                title="Nahlédnutí do paměti uživatele",
                description=f"<@{interaction.user.id}> zobrazil paměť <@{user.id}>",
                level=LogLevel.INFO,
                fields={"Uživatel": f"<@{user.id}>", "Provedl": f"<@{interaction.user.id}>"},
            )

    # Context Menu (Right-click) Commands on a Message
    async def _ctx_ai_reply(self, interaction: Interaction, message: discord.Message):
        """Generate a short reply to the selected message."""
        await interaction.response.defer(ephemeral=True)

        # A message with only an attachment or embed has no text to answer; sending
        # it to the model would be a blank request.
        if not (message.content or "").strip():
            return await interaction.followup.send(
                "Tahle zpráva neobsahuje žádný text.", ephemeral=True
            )

        # --- USAGE LIMIT GUARD ---
        ai_service = get_ai_service()
        if ai_service is None:
            return await interaction.followup.send(
                "AI teď není dostupná. Zkus to za chvíli.", ephemeral=True
            )
        allowed, counters = ai_service.check_and_count_user(str(interaction.user.id))
        if not allowed:
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Service",
                    title="User Limit Reached",
                    description=f"<@{interaction.user.id}> hit AI usage cap",
                    level=LogLevel.WARNING,
                    fields={
                        "Hour": f"{counters['hour']}/{ai_service.user_limits['per_hour']}",
                        "Day": f"{counters['day']}/{ai_service.user_limits['per_day']}",
                        "Week": f"{counters['week']}/{ai_service.user_limits['per_week']}",
                        "Command": "AI: Reply",
                    },
                )
            return await interaction.followup.send(
                _limit_message(ai_service, interaction.user.id), ephemeral=True
            )

        try:
            # Pull a bit of context (last 4 messages before the target)
            history: list[str] = []
            try:
                async for m in message.channel.history(limit=5, before=message, oldest_first=False):
                    if m.author.bot:
                        continue
                    history.append(f"{m.author.display_name}: {m.content}")
            except Exception:
                pass

            convo = list(reversed(history))  # earlier → later
            reply = await smart_reply(
                user_message=message.content,
                conversation_context=convo,
                bot_personality="helpful moderator bot",
                user_id=str(interaction.user.id),
            )

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="AI Reply Draft Generated",
                    description=f"<@{interaction.user.id}> generated AI reply draft",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Command": "AI: Reply",
                        "User": f"<@{interaction.user.id}>",
                        "Target Message": f"By {message.author.mention} in {message.channel.mention}",
                        "Reply Length": f"{len(reply)} chars",
                        "Status": "✅ Draft generated",
                    },
                )

            # Show and also offer to post it
            btn = discord.ui.Button(label="Post to channel", style=discord.ButtonStyle.primary)
            view = discord.ui.View(timeout=30)
            view.add_item(btn)

            async def _post_callback(i: Interaction):
                if i.user.id != interaction.user.id:
                    return await i.response.send_message(
                        "❌ Only the requester can post this.", ephemeral=True
                    )

                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="AI Commands",
                        title="AI Reply Posted",
                        description=f"<@{interaction.user.id}> posted AI reply via button",
                        level=LogLevel.SUCCESS,
                        fields={
                            "Original Command": "AI: Reply",
                            "User": f"<@{interaction.user.id}>",
                            "Action": "Posted via button",
                            "Reply Length": f"{len(reply)} chars",
                        },
                    )

                await i.response.send_message(
                    f"↪️ Replying to {message.author.mention}:\n{reply}", ephemeral=False
                )

            btn.callback = _post_callback  # type: ignore
            await interaction.followup.send(
                f"**AI reply draft (ephemeral):**\n{reply}", view=view, ephemeral=True
            )
        except Exception as e:
            ai_service.rollback_user_count(str(interaction.user.id))
            logger.exception("ctx_ai_reply failed")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=e,
                    context=f"ctx_ai_reply failed - user: {interaction.user.id}, message: {message.id}",
                )
            await interaction.followup.send(f"❌ AI reply failed: {e}", ephemeral=True)

    async def _ctx_ai_summarize(self, interaction: Interaction, message: discord.Message):
        """Summarize the selected message briefly."""
        await interaction.response.defer(ephemeral=True)

        # A message with only an attachment or embed has no text to answer; sending
        # it to the model would be a blank request.
        if not (message.content or "").strip():
            return await interaction.followup.send(
                "Tahle zpráva neobsahuje žádný text.", ephemeral=True
            )

        # --- USAGE LIMIT GUARD ---
        ai_service = get_ai_service()
        if ai_service is None:
            return await interaction.followup.send(
                "AI teď není dostupná. Zkus to za chvíli.", ephemeral=True
            )
        allowed, counters = ai_service.check_and_count_user(str(interaction.user.id))
        if not allowed:
            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Service",
                    title="User Limit Reached",
                    description=f"<@{interaction.user.id}> hit AI usage cap",
                    level=LogLevel.WARNING,
                    fields={
                        "Hour": f"{counters['hour']}/{ai_service.user_limits['per_hour']}",
                        "Day": f"{counters['day']}/{ai_service.user_limits['per_day']}",
                        "Week": f"{counters['week']}/{ai_service.user_limits['per_week']}",
                        "Command": "AI: Summarize",
                    },
                )
            return await interaction.followup.send(
                _limit_message(ai_service, interaction.user.id), ephemeral=True
            )

        try:
            prompt = (
                "Summarize the following message for a Discord chat in 1–2 sentences. "
                "Be neutral, factual, and concise.\n\n"
                f"Message by {message.author.display_name}:\n```{message.content[:1800]}```"
            )
            summary = await ask_ai(
                prompt=prompt,
                system_context="You are a concise summarizer.",
                max_length=160,
                creativity=0.2,
                purpose="summary",
                user_id=str(interaction.user.id),
            )

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Commands",
                    title="AI Summary Generated",
                    description=f"<@{interaction.user.id}> generated AI summary",
                    level=LogLevel.SUCCESS,
                    fields={
                        "Command": "AI: Summarize",
                        "User": f"<@{interaction.user.id}>",
                        "Target Message": f"By {message.author.mention} in {message.channel.mention}",
                        "Original Length": f"{len(message.content)} chars",
                        "Summary Length": f"{len(summary)} chars",
                        "Status": "✅ Success",
                    },
                )

            await interaction.followup.send(f"**Summary:** {summary}", ephemeral=True)
        except Exception as e:
            ai_service.rollback_user_count(str(interaction.user.id))
            logger.exception("ctx_ai_summarize failed")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=e,
                    context=f"ctx_ai_summarize failed - user: {interaction.user.id}, message: {message.id}",
                )
            await interaction.followup.send(f"❌ AI summarize failed: {e}", ephemeral=True)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """
        Publicly reply when the bot is mentioned in a message.
        Uses natural reply styles; serious topics/channels always stay factual.
        """
        try:
            # Ignore DMs and bot messages
            if message.author.bot or message.guild is None:
                return

            if not self.bot.user:
                return

            # Feature toggles from config (safe defaults)
            if hasattr(self.bot, "config"):
                if getattr(self.bot.config, "ai_reply_on_mention", True) is False:
                    return
                personas_enabled = getattr(self.bot.config, "ai_personas_enabled", True)
            else:
                personas_enabled = True

            # Is the bot mentioned?
            if getattr(message, "webhook_id", None) is None and getattr(
                message, "type", discord.MessageType.default
            ) in {discord.MessageType.default, discord.MessageType.reply}:
                self._observe_degeneral_language(
                    message.content or "", message.guild.id, message.channel.id
                )
            bot_id = self.bot.user.id
            mentioned = False
            if message.mentions and any(u.id == bot_id for u in message.mentions):
                mentioned = True
            else:
                raw = message.content or ""
                if f"<@{bot_id}>" in raw or f"<@!{bot_id}>" in raw:
                    mentioned = True
            if not mentioned:
                await self._maybe_degeneral_reply(message)
                return

            # A price trigger owns this mention before any AI quota or inference.
            get_cog = getattr(self.bot, "get_cog", None)
            price_cog = get_cog("PriceWatchCog") if callable(get_cog) else None
            reply_to_keywords = getattr(price_cog, "reply_to_keywords", None)
            if callable(reply_to_keywords) and await reply_to_keywords(message):
                return

            ai_service = get_ai_service()
            if not ai_service:
                return

            # Strip the bot mention(s) from the text early to detect empty pings.
            raw = message.content or ""
            clean_text = raw.replace(self.bot.user.mention, "")
            clean_text = clean_text.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "").strip()

            # If this is a reply to another message, treat the replied-to content
            # as the subject when the user only pinged the bot (e.g. "@bot ?").
            replied_to: discord.Message | None = None
            ref = getattr(message, "reference", None)
            if ref is not None:
                replied_to = getattr(ref, "resolved", None)
                if replied_to is None and getattr(ref, "message_id", None):
                    try:
                        replied_to = await message.channel.fetch_message(ref.message_id)
                    except Exception:
                        replied_to = None

            # Public answers only in allowlisted channels; elsewhere a private
            # "whisper" offer (or nothing for a bare ping).
            if not self._public_ai_allowed(message.channel):
                whisper_query = clean_text
                if replied_to and replied_to.content:
                    whisper_query = (
                        f"{clean_text}\n\n[Reaguje na zprávu]: {replied_to.content[:600]}"
                        if clean_text
                        else replied_to.content
                    )
                if whisper_query and not refuse_and_log(
                    getattr(message.channel, "id", None),
                    getattr(self.bot, "config", None),
                    kdo="AI nabídka soukromé odpovědi",
                ):
                    await self._offer_whisper(message, whisper_query)
                return

            # Empty mention with no reply context: nudge the user instead of
            # feeding the model a bare mention (which produced "dumb" replies).
            if not clean_text and not (replied_to and replied_to.content):
                with contextlib.suppress(Exception):
                    await message.reply(
                        content="Ahoj! Napiš mi za zmínku i otázku 🙂 (např. `@bot jak na rekurzi v Pythonu?`)",
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                return

            # --- USAGE LIMIT GUARD ---
            # Honeypot channel: the bot must not post there even when tagged.
            # Exactly that happened: people mentioned it in the honeypot and it
            # replied, bringing noise into the trap in which real hits get lost.
            if refuse_and_log(
                getattr(message.channel, "id", None),
                getattr(self.bot, "config", None),
                kdo="AI odpověď na zmínku",
            ):
                return

            allowed, counters = ai_service.check_and_count_user(str(message.author.id))
            if not allowed:
                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="AI Service",
                        title="User Limit Reached",
                        description=f"<@{message.author.id}> hit AI usage cap (mention reply)",
                        level=LogLevel.WARNING,
                        fields={
                            "Hour": f"{counters['hour']}/{ai_service.user_limits['per_hour']}",
                            "Day": f"{counters['day']}/{ai_service.user_limits['per_day']}",
                            "Week": f"{counters['week']}/{ai_service.user_limits['per_week']}",
                            "Channel": f"{message.channel.mention}",
                        },
                    )
                # This used to just `return`: the person wrote to the bot and got
                # NOTHING. The only one who learned about the limit was the admin log.
                #
                # An ephemeral reply does not exist for a plain message (only for
                # interactions) and DMs are blocked due to Discord's quarantine,
                # so what is left is a short reply that disappears after a while.
                # The person is looking at the screen (they just wrote something),
                # so they will see it, and the channel stays clean.
                with contextlib.suppress(Exception):
                    await message.reply(
                        content=_limit_message(ai_service, message.author.id),
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                        delete_after=25,
                    )
                return

            # Build the effective query: the user's text, or (if they only pinged
            # the bot) the message they replied to.
            effective_query = clean_text
            if not effective_query and replied_to and replied_to.content:
                effective_query = replied_to.content
            elif clean_text and replied_to and replied_to.content:
                # User asked about a specific message — give the model both.
                effective_query = (
                    f"{clean_text}\n\n[Reaguje na zprávu od "
                    f"{replied_to.author.display_name}]: {replied_to.content[:600]}"
                )

            # --- INTENT ROUTING (gif / web search) -----------------------
            # Cheap heuristic first: only spend an AI intent call when the
            # message actually contains a gif/search trigger word. Anything
            # else skips straight to the normal chat reply (no extra AI call).
            if _has_intent_trigger(clean_text or effective_query):
                try:
                    intent = await ai_service.classify_chat_intent(clean_text or effective_query)
                except Exception as e:
                    logger.debug(
                        "intent classification failed: %s",
                        (
                            type(e).__name__
                            if is_degeneral_scope(
                                message.guild.id,
                                message.channel.id,
                                getattr(getattr(self.bot, "config", None), "guild_id", 0),
                            )
                            else e
                        ),
                    )
                    intent = {"action": "chat", "query": ""}

                action = intent.get("action", "chat")
                iquery = (intent.get("query") or "").strip()

                if action == "gif" and iquery:
                    try:
                        async with message.channel.typing():
                            await self._handle_gif_intent(message, iquery)
                    except Exception:
                        await self._handle_gif_intent(message, iquery)
                    return
                if action == "web" and iquery:
                    try:
                        async with message.channel.typing():
                            await self._handle_web_intent(message, iquery)
                    except Exception:
                        await self._handle_web_intent(message, iquery)
                    return
                # action == "chat" (or empty query): fall through to chat reply.

            # Detect serious/informational messages before style selection.
            private_room = is_degeneral_scope(
                message.guild.id,
                message.channel.id,
                getattr(getattr(self.bot, "config", None), "guild_id", 0),
            )
            room_persona = (
                ai_service.degeneral_persona_for(
                    effective_query,
                    guild_id=message.guild.id,
                    channel_id=message.channel.id,
                    conversation_language=self._degeneral_language,
                )
                if private_room
                else None
            )
            is_serious = (
                is_sensitive_text(effective_query)
                if room_persona
                else self._looks_serious(effective_query)
            )

            # Channel-level serious gating (informational/serious channels).
            channel_is_serious = self._channel_is_serious(message.channel)
            style_key = self._reply_styles.get((int(message.guild.id), int(message.author.id)))
            use_persona = (
                personas_enabled
                and style_key != "off"
                and not is_serious
                and (bool(room_persona) or not channel_is_serious)
            )

            # --- RANDOM GIF EASTER EGG -----------------------------------
            # On normal (non-serious) chat, occasionally reply with a random
            # GIF from the admin pool instead of calling the model. This is the
            # cheapest possible "reply" (no AI tokens). Serious messages/channels
            # AND real questions always get a real answer. Fully graceful:
            # empty pool / DB down / failed roll → fall through to the normal
            # AI reply below.
            if (
                use_persona
                and not private_room
                and not _looks_like_question(effective_query)
                and await self._maybe_random_gif(message)
            ):
                return

            # Build small recent human-only context
            history_lines: list[str] = []
            if private_room:
                history_lines = await self._room_context(message)
                effective_query = f"{_display_name(message.author)}: {effective_query}"
            else:
                try:
                    async for m in message.channel.history(
                        limit=6, before=message, oldest_first=False
                    ):
                        if m.author.bot:
                            continue
                        if not m.content:
                            continue
                        history_lines.append(f"{m.author.display_name}: {m.content[:400]}")
                except Exception:
                    pass
                history_lines = list(reversed(history_lines))

            # Optional KB grounding: pull a couple of relevant server facts.
            kb_facts = await self._kb_grounding(effective_query)

            # Catalog grounding: mentioning a course code (470-2110) or course
            # abbreviation (MA1), asking for a staff contact ("kde sedí Gajdoš")
            # or about the study office pulls facts from the VŠB crawler (schema
            # web, read-only). Shares the block with the KB, so the model gets a
            # single set of "facts from the server".
            try:
                from bot.database.database_service import database_service
                from bot.utils.vsb_katalog import (
                    office_hours_grounding,
                    people_grounding,
                    subject_grounding,
                )

                pool = getattr(database_service, "pool", None)
                for grounding in (subject_grounding, people_grounding, office_hours_grounding):
                    facts = await grounding(pool, effective_query)
                    if facts:
                        kb_facts = f"{kb_facts}\n{facts}" if kb_facts else facts
            except Exception:
                pass

            # A personal style never overrides the serious-topic/channel gates.
            # Show a typing indicator so users see the bot "thinking".
            try:
                async with message.channel.typing():
                    reply_text = await ai_service.generate_chat_reply(
                        user_message=effective_query,
                        conversation_context=history_lines,
                        user_id=str(message.author.id),
                        channel_id=getattr(message.channel, "id", None),
                        guild_id=message.guild.id,
                        conversation_language=self._degeneral_language if private_room else None,
                        temperature=0.65 if use_persona else 0.45,
                        model=None,  # use current default chat model
                        funny=use_persona,
                        persona=(
                            self._reply_persona(
                                ai_service,
                                message.guild.id,
                                message.author.id,
                                message.channel.id,
                                effective_query,
                            )
                            if use_persona
                            else None
                        ),
                        kb_facts=kb_facts,
                    )
            except BudgetExceededError as e:
                # NEVER silent: tell the user the budget is exhausted.
                # No reply was produced → give the burned usage slot back.
                ai_service.rollback_user_count(str(message.author.id))
                with contextlib.suppress(Exception):
                    await message.reply(
                        content=f"⚠️ {e}",
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                if self.embed_logger:
                    await self.embed_logger.log_warning(
                        title="AI Budget Exhausted (mention)",
                        description="Mention reply blocked by monthly budget cut-off.",
                        fields={"Channel": f"{message.channel.id}", "User": f"{message.author.id}"},
                    )
                return
            except RateLimitError as e:
                # NEVER silent: short "zkus to za chvilku" instead of nothing.
                ai_service.rollback_user_count(str(message.author.id))
                with contextlib.suppress(Exception):
                    await message.reply(
                        content=f"⏳ {e}",
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                if self.embed_logger:
                    await self.embed_logger.log_warning(
                        title="AI Rate Limited (mention)",
                        description="Mention reply blocked by service-level rate limit.",
                        fields={"Channel": f"{message.channel.id}", "User": f"{message.author.id}"},
                    )
                return
            except Exception as e:
                # Failed call must not burn the user's usage slot.
                ai_service.rollback_user_count(str(message.author.id))
                if self.embed_logger:
                    await self.embed_logger.log_error(
                        service="AI Commands",
                        error=RuntimeError(type(e).__name__) if private_room else e,
                        context=f"Mention reply generation failed in #{message.channel.id}",
                    )
                return

            # An empty reply from the model is not Discord's error, it is ours.
            #
            # `generate_chat_reply` can return an empty string without raising:
            # the model simply writes nothing (happens on odd inputs or when the
            # whole reply gets filtered). Passing it on meant
            # `400 (50006): Cannot send an empty message`: the person wrote to
            # the bot and **got nothing at all**, and the admin log showed it as
            # a Discord error. 10 occurrences that day between 14:31 and 16:46.
            #
            # The slot is refunded: the user should not pay for an empty reply.
            if not (reply_text or "").strip():
                ai_service.rollback_user_count(str(message.author.id))
                logger.info(
                    "Prázdná odpověď modelu na zmínku v #%s od %s",
                    getattr(message.channel, "id", "?"),
                    message.author.id,
                )
                with contextlib.suppress(Exception):
                    await message.reply(
                        content=(
                            "Na tohle mi nic rozumného nevyšlo. Zkus to prosím "
                            "říct jinak, nebo se zeptej znovu.\n"
                            "*I could not come up with a reply — try rephrasing.*"
                        ),
                        mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                return

            # Post publicly as a reply. Use a reference with fail_if_not_exists=False
            # so that if the original message was deleted (by the user or moderation)
            # between generating the reply and sending it, Discord sends a normal
            # message instead of raising 400 (50035: Unknown message).
            try:
                await message.channel.send(
                    content=reply_text[:1900],
                    reference=message.to_reference(fail_if_not_exists=False),
                    allowed_mentions=discord.AllowedMentions(
                        users=True, roles=False, everyone=False, replied_user=False
                    ),
                )

                if self.embed_logger:
                    persona_label = "fun" if use_persona else "serious"
                    await self.embed_logger.log_custom(
                        service="AI Commands",
                        title="Mention Reply Posted",
                        description=f"Bot replied publicly to a mention by <@{message.author.id}>",
                        level=LogLevel.SUCCESS,
                        fields={
                            "Channel": message.channel.mention,
                            "Mode": persona_label,
                            "Reply Length": f"{len(reply_text)}",
                            "User": f"<@{message.author.id}>",
                        },
                    )
            except discord.Forbidden as e:
                if self.embed_logger:
                    await self.embed_logger.log_error(
                        service="AI Commands",
                        error=RuntimeError(type(e).__name__) if private_room else e,
                        context=f"Permission error sending mention reply in #{message.channel.id}",
                    )
            except Exception as e:
                if self.embed_logger:
                    await self.embed_logger.log_error(
                        service="AI Commands",
                        error=RuntimeError(type(e).__name__) if private_room else e,
                        context=f"Failed to send mention reply in #{message.channel.id}",
                    )
        except Exception as e:
            if is_degeneral_scope(
                getattr(getattr(message, "guild", None), "id", None),
                getattr(message.channel, "id", None),
                getattr(getattr(self.bot, "config", None), "guild_id", 0),
            ):
                logger.warning("Degeneral mention handler failed: %s", type(e).__name__)
            else:
                logger.exception("Unhandled error in on_message mention handler: %s", e)

    # ---- AI cost / usage reporting ----

    def _get_usage_service(self):
        """Resolve the shared provider ledger used by the real inference path."""
        ai = get_ai_service()
        return (
            (getattr(ai, "budget_service", None) or getattr(ai, "usage_service", None))
            if ai
            else None
        )

    def _is_ai_admin(self, user: discord.abc.User, member: discord.Member | None = None) -> bool:
        """Allow admins / Manage Server, or configured TESTER_IDS."""
        cfg = getattr(self.bot, "config", None)
        tester_ids = set(getattr(cfg, "tester_ids", []) or []) if cfg else set()
        if int(user.id) in tester_ids:
            return True
        m = member or (user if isinstance(user, discord.Member) else None)
        if m and m.guild_permissions:
            return bool(m.guild_permissions.administrator or m.guild_permissions.manage_guild)
        return False

    async def _build_usage_embed(self, usage_service) -> discord.Embed:
        data = await usage_service.month_breakdown()
        spend = data["total_usd"]
        budget = getattr(usage_service, "monthly_budget_usd", 0.0)
        reserved = data.get("reserved_usd", 0)
        remaining = max(0, budget - spend - reserved)
        pct = ((spend + reserved) / budget * 100.0) if budget > 0 else 100.0

        color = discord.Color.green()
        if pct >= 100:
            color = discord.Color.red()
        elif pct >= 80:
            color = discord.Color.orange()

        em = discord.Embed(title="🤖💸 AI Usage (tento měsíc)", color=color)
        em.add_field(name="Útrata (odhad)", value=f"${spend:.4f}", inline=True)
        em.add_field(name="Rozpočet", value=f"${budget:.2f}", inline=True)
        em.add_field(name="Zbývá", value=f"${remaining:.4f}", inline=True)
        em.add_field(
            name="Rezervace včetně nejistých pokusů", value=f"${reserved:.4f}", inline=False
        )
        if "today_usd" in data:
            em.add_field(
                name="Dnešní potvrzená spotřeba", value=f"${data['today_usd']:.4f}", inline=True
            )
        if data.get("projection_usd") is not None:
            em.add_field(
                name="Prognóza období", value=f"${data['projection_usd']:.2f}", inline=True
            )
        if data.get("provider_states"):
            em.add_field(
                name="Stav providerů",
                value="\n".join(
                    f"{provider}: {state['state']} ({state['reason'] or '—'})"
                    for provider, state in data["provider_states"].items()
                ),
                inline=False,
            )
        ai = get_ai_service()
        if ai and hasattr(ai, "provider_snapshot"):
            state = ai.provider_snapshot()
            em.add_field(
                name="Skutečný provider / poslední model",
                value=f"{state['provider']} / {state['model'] or '—'}",
                inline=False,
            )
            if state.get("fallback_reason"):
                em.add_field(name="Důvod fallbacku", value=state["fallback_reason"], inline=False)
        if data.get("by_provider"):
            em.add_field(
                name="Obálky providerů",
                value="\n".join(
                    f"{provider}: ${(values['actual'] + values['reserved']) / 1000000:.4f} / ${190 if provider == 'anthropic' else 10}"
                    for provider, values in data["by_provider"].items()
                ),
                inline=False,
            )
        if data.get("period_start"):
            em.add_field(
                name="Účetní období",
                value=f"{data['period_start']} → {data['period_end']}",
                inline=False,
            )

        # Visual budget bar (10 segments).
        filled = max(0, min(10, round(pct / 10.0)))
        bar = "█" * filled + "░" * (10 - filled)
        em.add_field(name="Vyčerpáno", value=f"`{bar}` {pct:.1f}%", inline=False)

        em.add_field(
            name="Tokeny",
            value=f"in {data['total_prompt_tokens']:,} / out {data['total_completion_tokens']:,}",
            inline=True,
        )

        # Cache effectiveness (token savings indicator).
        ai = get_ai_service()
        if ai and hasattr(ai, "cache_stats"):
            try:
                cs = ai.cache_stats()
                em.add_field(
                    name="Cache",
                    value=(
                        f"hits {cs['hits']} / miss {cs['misses']} "
                        f"({cs['hit_ratio'] * 100:.0f}% hit, size {cs['size']})"
                    ),
                    inline=True,
                )
            except Exception:
                pass

        if data["by_purpose"]:
            lines = [
                f"• **{p}**: ${v['cost']:.4f}  (in {v['prompt']:,}/out {v['completion']:,})"
                for p, v in data["by_purpose"].items()
            ]
            em.add_field(name="Podle účelu", value="\n".join(lines)[:1024], inline=False)
        if data["by_model"]:
            lines = [f"• `{m}`: ${v['cost']:.4f}" for m, v in list(data["by_model"].items())[:10]]
            em.add_field(name="Podle modelu", value="\n".join(lines)[:1024], inline=False)
        return em

    @commands.command(name="aiusage")
    async def aiusage_prefix(self, ctx: commands.Context):
        """Show this month's AI token usage and estimated Groq spend (admin/tester only)."""
        if not self._is_ai_admin(
            ctx.author, ctx.author if isinstance(ctx.author, discord.Member) else None
        ):
            return await ctx.reply("❌ Nemáš oprávnění na tento příkaz.", mention_author=False)
        usage_service = self._get_usage_service()
        if not usage_service:
            return await ctx.reply(
                "⚠️ Sledování AI nákladů není dostupné (GroqUsageService není připojen).",
                mention_author=False,
            )
        try:
            em = await self._build_usage_embed(usage_service)
            await ctx.reply(embed=em, mention_author=False)
        except Exception as e:
            logger.exception("aiusage failed")
            await ctx.reply(f"❌ Nepodařilo se načíst AI usage: {e}", mention_author=False)

    @ai_admin.command(name="usage", description="Show this month's estimated AI spend.")
    @app_commands.checks.has_permissions(administrator=True)
    async def ai_usage_slash(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        usage_service = self._get_usage_service()
        if not usage_service:
            return await interaction.followup.send(
                "⚠️ Sledování AI nákladů není dostupné (GroqUsageService není připojen).",
                ephemeral=True,
            )
        try:
            em = await self._build_usage_embed(usage_service)
            await interaction.followup.send(embed=em, ephemeral=True)
        except Exception as e:
            logger.exception("ai_usage_slash failed")
            await interaction.followup.send(
                f"❌ Nepodařilo se načíst AI usage: {e}", ephemeral=True
            )

    @ai_admin.command(
        name="refresh", description="Confirm restored credit and unblock the AI providers."
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def ai_recover(self, interaction: Interaction) -> Any:
        await interaction.response.defer(ephemeral=True)
        service = get_ai_service()
        if service is None:
            return await interaction.followup.send("AI služba není připravená.", ephemeral=True)
        try:
            # This is an explicit admin confirmation, never a calendar-triggered
            # reset. It lists models but performs no inference call.
            if service.anthropic_api_key:
                service.supported_anthropic_models = await service._anthropic_client().models()
            if service.groq_api_key:
                await service.refresh_supported_models()
            await service.reset_provider_breaker("anthropic")
            await service.reset_provider_breaker("groq")
            await interaction.followup.send(
                "Blokace providerů uvolněna po potvrzení správce. Další požadavek stále ověří model, kvóty a rozpočet.",
                ephemeral=True,
            )
        except Exception:
            await interaction.followup.send(
                "Stav providerů nebo účetní evidence nelze ověřit; placené volání zůstává omezené.",
                ephemeral=True,
            )

    @ai_admin.command(
        name="channels", description="Show or change where the AI may answer publicly."
    )
    @app_commands.describe(
        action="What to do (default: show the list)",
        channel="Channel to allow or deny (default: this channel)",
        outside="Behaviour outside the list: private 'whisper' button or silence",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Show list", value="list"),
            app_commands.Choice(name="Allow channel", value="allow"),
            app_commands.Choice(name="Deny channel", value="deny"),
        ],
        outside=[
            app_commands.Choice(name="Offer a private answer (whisper)", value="whisper"),
            app_commands.Choice(name="Stay silent", value="silent"),
        ],
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def ai_channels_cmd(
        self,
        interaction: Interaction,
        action: str = "list",
        channel: discord.TextChannel | None = None,
        outside: str | None = None,
    ) -> Any:
        cfg = get_config_service()
        section = self._ai_channels_section()
        if action in ("allow", "deny") or outside:
            if cfg is None:
                return await interaction.response.send_message(
                    "Konfigurace teď není dostupná (databáze?).", ephemeral=True
                )
            patch: dict[str, Any] = {}
            if action in ("allow", "deny"):
                target_id = channel.id if channel else interaction.channel_id
                if target_id is None:
                    return await interaction.response.send_message(
                        "Nevím, který kanál myslíš.", ephemeral=True
                    )
                patch["allowed"] = ai_channels.with_channel(
                    section, int(target_id), action == "allow"
                )
            if outside:
                patch["outside"] = outside
            if not await cfg.patch_section(
                ai_channels.SECTION, patch, updated_by=f"discord:{interaction.user.id}"
            ):
                return await interaction.response.send_message(
                    "Uložení selhalo, nic se nezměnilo.", ephemeral=True
                )
            logger.info("[AI] %s changed ai_channels: %s", interaction.user.id, patch)
            section = self._ai_channels_section()
        mode = ai_channels.outside_mode(section)
        await interaction.response.send_message(
            f"🤖 AI veřejně odpovídá v: {self._allowed_mentions_text()}\n"
            "Mimo seznam: "
            + ("nabídne odpověď jen pro tazatele 🤫" if mode == "whisper" else "mlčí")
            + "\n-# Price reactions to brand names are not affected.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    # Admin: config viewer
    @ai_admin.command(name="config", description="Show AI service configuration and models.")
    @app_commands.checks.has_permissions(administrator=True)
    async def ai_config(self, interaction: Interaction):
        await interaction.response.defer(ephemeral=True)
        cfg = get_ai_config()
        if cfg.get("service_status") != "active":
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="AI Commands",
                    error=Exception("AI service not initialized"),
                    context=f"ai_config command by {interaction.user.id}",
                )
            return await interaction.followup.send(
                "❌ AI service is not initialized.", ephemeral=True
            )

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="AI Commands",
                title="AI Config Viewed",
                description=f"<@{interaction.user.id}> viewed AI configuration",
                level=LogLevel.INFO,
                fields={
                    "Command": "/ai config",
                    "Executed By": f"<@{interaction.user.id}>",
                    "Models Available": str(len(cfg.get("available_models", []))),
                    "Current Model": cfg.get("default_model_display", "unknown"),
                },
            )

        # Header embed (no huge fields)
        header = discord.Embed(title="🤖 AI Service Configuration", color=discord.Color.blue())
        header.add_field(name="Provider", value=cfg["provider"], inline=True)
        header.add_field(name="Status", value=cfg["service_status"], inline=True)
        header.add_field(
            name="Default Model",
            value=f"{cfg['default_model_display']}\n`{cfg['default_model_api']}`",
            inline=False,
        )
        header.add_field(
            name="Pomocné úlohy",
            value="claude-haiku-5-5 / high (nebo ověřený Groq fallback)",
            inline=False,
        )
        header.add_field(
            name="Konfigurovaný provider",
            value=cfg.get("configured_provider", "unknown"),
            inline=True,
        )
        header.add_field(
            name="Poslední skutečný model", value=cfg.get("model") or "zatím nevoláno", inline=False
        )
        if cfg.get("fallback_reason"):
            header.add_field(name="Fallback", value=cfg["fallback_reason"], inline=False)
        header.add_field(name="Rate Limit", value=f"{cfg['rate_limit_rpm']} req/min", inline=True)
        header.add_field(name="Base URL", value=f"`{cfg['base_url']}`", inline=False)

        # Build the models list as plain lines first
        lines = []
        for m in sorted(cfg["available_models"], key=lambda x: x["display"].lower()):
            star = "⭐" if m["key"] == cfg["default_model_key"] else "•"
            price_in = f"${m['in_price']:.2f}" if m["in_price"] is not None else "n/a"
            price_out = f"${m['out_price']:.2f}" if m["out_price"] is not None else "n/a"
            lines.append(
                f"{star} **{m['display']}**\n"
                f"   key: `{m['key']}` → api: `{m['api_name']}`\n"
                f"   ctx: {m['ctx']:,}  |  speed: {m['tps']}/s  |  in: {price_in}/MTok  |  out: {price_out}/MTok"
            )

        # Chunk lines into embed descriptions ≤ 1900 chars
        def chunk_lines_to_strings(items, limit=1900):
            chunks, cur = [], ""
            for ln in items:
                # +1 for newline between lines
                if len(cur) + len(ln) + 1 > limit:
                    if cur:
                        chunks.append(cur)
                    cur = ln
                else:
                    cur = (cur + "\n" + ln) if cur else ln
            if cur:
                chunks.append(cur)
            return chunks

        model_chunks = chunk_lines_to_strings(lines, limit=1900)

        # Build embeds: first is header, then 1..N "Models" embeds
        embeds: list[discord.Embed] = [header]
        for i, chunk in enumerate(model_chunks, 1):
            em = discord.Embed(
                title=f"Models ({i}/{len(model_chunks)})",
                description=chunk,
                color=discord.Color.blurple(),
            )
            embeds.append(em)

        # Discord allows up to 10 embeds per message; send in batches if needed
        MAX_EMBEDS_PER_MESSAGE = 10
        sent_first = False
        for i in range(0, len(embeds), MAX_EMBEDS_PER_MESSAGE):
            batch = embeds[i : i + MAX_EMBEDS_PER_MESSAGE]
            if not sent_first:
                await interaction.followup.send(embeds=batch, ephemeral=True)
                sent_first = True
            else:
                await interaction.followup.send(embeds=batch, ephemeral=True)

    # Admin: set model with autocomplete
    async def _model_autocomplete(self, interaction: Interaction, current: str):
        reg = get_ai_model_registry()
        choices = []
        needle = (current or "").lower()
        for k, v in reg.items():
            label = f"{v['display']} ({k})"
            if not needle or needle in k.lower() or needle in v["display"].lower():
                choices.append(app_commands.Choice(name=label[:100], value=k[:100]))
            if len(choices) >= 20:
                break
        return choices

    @ai_admin.command(name="set-model", description="Set the default AI model.")
    @app_commands.describe(model_key="Model key (use autocomplete or /ai-admin config)")
    @app_commands.autocomplete(model_key=_model_autocomplete)
    @app_commands.checks.has_permissions(administrator=True)
    async def ai_set_model(self, interaction: Interaction, model_key: str):
        await interaction.response.defer(ephemeral=True)
        reg = get_ai_model_registry()

        # Get AI service for logging
        ai_service = get_ai_service()

        if model_key not in reg:
            # allow raw API name as advanced escape hatch
            if ai_service:
                await ai_service.set_default_model(model_key, str(interaction.user.id))
            else:
                set_ai_default_model(model_key)

            if self.embed_logger:
                await self.embed_logger.log_custom(
                    service="AI Configuration",
                    title="AI Model Set (Raw API Name)",
                    description=f"<@{interaction.user.id}> set AI model to raw API name",
                    level=LogLevel.WARNING,
                    fields={
                        "Command": "/ai set_model",
                        "Executed By": f"<@{interaction.user.id}>",
                        "Model Key": f"`{model_key}`",
                        "Type": "Raw API Name (not in registry)",
                        "Warning": "Provider may reject if invalid",
                        "Status": "⚠️ Set with warning",
                    },
                )

            return await interaction.followup.send(
                f"⚠️ `{model_key}` is not in registry; set as raw API name. "
                f"If provider rejects it, switch to a known key from `/ai-admin config`.",
                ephemeral=True,
            )

        # Set registered model
        if ai_service:
            await ai_service.set_default_model(model_key, str(interaction.user.id))
        else:
            set_ai_default_model(model_key)

        info = reg[model_key]

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="AI Configuration",
                title="AI Default Model Changed",
                description=f"<@{interaction.user.id}> changed the default AI model",
                level=LogLevel.SUCCESS,
                fields={
                    "Command": "/ai set_model",
                    "Executed By": f"<@{interaction.user.id}>",
                    "New Model": info["display"],
                    "Model Key": f"`{model_key}`",
                    "API Name": f"`{info['api_name']}`",
                    "Context Length": f"{info['ctx']:,}",
                    "Speed": f"~{info['tps']}/s",
                    "Status": "✅ Successfully changed",
                },
            )

        await interaction.followup.send(
            f"✅ Default model set to **{info['display']}**\n`{info['api_name']}` (ctx {info['ctx']:,}, ~{info['tps']}/s).",
            ephemeral=True,
        )
