# bot/cogs/messages_cog.py
#
# Zprávy, které si server nastavuje z webu (kontrakt
# docs/2026-07-28-db-kontrakt-web.md §3.2 a §7):
#
#   * uvítací a rozlučková zpráva      — sekce ``messages.welcome`` / ``goodbye``
#   * automatické role při vstupu      — sekce ``messages.autorole``, a to
#     JAKO JEDINÝ ZDROJ: `onboarding_extras_cog` měl vlastní tabulku, obě cesty
#     běžely vedle sebe a nováček dostal součet. Od 2026-07-28 rozdává role jen
#     tenhle cog a příkaz `/autorole` píše sem (viz `migrate_legacy_autoroles`).
#   * reakce na klíčová slova          — sekce ``messages.keywords``
#   * plánované a opakované zprávy     — tabulka ``scheduled_messages``
#
# PROČ VŠECHNO V JEDNOM COGU
# --------------------------
# Jsou to čtyři funkce, ale jedna myšlenka: „web napsal zprávu, bot ji pošle“.
# Sdílejí validaci payloadu (§5.1), dosazování proměnných, jednu cestu
# k rozlišení kanálu a jednu politiku selhání. Rozdělené do čtyř cogů by se ty
# čtyři kopie rozešly.
#
# POLITIKA SELHÁNÍ (platí pro celý soubor)
# ----------------------------------------
#   * VŠECHNO JE VYPNUTÉ, dokud to web nezapne. Cog se načte vždycky, ale
#     s výchozí konfigurací nic neposílá a nic nepřiděluje.
#   * Špatná konfigurace je DATA, ne výjimka: vadný regex, smazaný kanál nebo
#     role nad botem znamenají přeskočené pravidlo a řádek v logu.
#   * Plánovaná zpráva se nikdy neopakuje donekonečna. Nepoužitelný payload
#     nebo nemožný termín plán vypne a napíše proč do `last_error`, aby to web
#     ukázal u řádku.
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import UTC, datetime
from typing import Any

import discord
from discord.ext import commands

from bot.database.database_service import database_service
from bot.database.queries.scheduled_messages_queries import ScheduledMessagesQueries
from bot.utils.channel_guard import refuse_and_log
from bot.utils.messages_config import (
    MESSAGES_DEFAULTS,
    compile_command_rules,
    compile_keyword_rules,
    merge_legacy_autoroles,
    normalize_messages_config,
    parse_command_invocation,
    rule_applies,
    rule_matches,
    validate_message_payload,
)
from bot.utils.panel_payload import describe_errors
from bot.utils.schedule_logic import is_stale_once, plan_next_run
from bot.utils.variables import build_context, highest_role_name, render_spec

logger = logging.getLogger(__name__)

#: Jak často se kouká na splatné plánované zprávy. Třicet vteřin je kompromis:
#: minutová přesnost cronu se udrží a databáze dostane dva dotazy za minutu.
SCHEDULE_INTERVAL_S = 30.0
SCHEDULE_BATCH = 50

#: Zprávy do veřejných kanálů echují jméno uživatele. Zmínka na konkrétního
#: člověka projít smí, hromadné @everyone/@here nikdy — ani kdyby si ho někdo
#: dal do přezdívky nebo do textu uvítačky.
_MENTIONS = discord.AllowedMentions(users=True, roles=False, everyone=False)


def message_kwargs(spec: dict[str, Any]) -> dict[str, Any]:
    """
    Zvalidovaný spec -> argumenty pro ``channel.send``.

    Bez ``view``: zprávy z téhle sekce nemají komponenty (viz
    :func:`bot.utils.messages_config.validate_message_payload`). Kdyby je měly,
    potřebovaly by persistent view a ta má svůj vlastní život ve
    ``web_panels_cog``.
    """
    embed = discord.Embed.from_dict(spec["embed"]) if spec.get("embed") else None
    return {"content": spec.get("content") or None, "embed": embed}


class MessagesCog(commands.Cog):
    """Uvítání, rozloučení, autorole, klíčová slova a plánované zprávy."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        # Výchozí stav = všechno vypnuté. Než doběhne první načtení overlay,
        # cog existuje, ale nic nedělá.
        self.cfg = normalize_messages_config(MESSAGES_DEFAULTS)
        self._reloads = -1
        # Zkompilovaná pravidla klíčových slov. Kompiluje se při přenačtení
        # konfigurace, ne u každé zprávy.
        self._rules: list[dict[str, Any]] = []
        self._rule_problems: list[str] = []
        # Vlastní příkazy: mapa jméno -> příkaz, kvůli O(1) hledání v on_message.
        self._cmds: dict[str, dict[str, Any]] = {}
        self._cmd_problems: list[str] = []
        # (id pravidla, id kanálu) -> kdy naposledy zabralo. Sdílené s příkazy;
        # klíč příkazu má předponu "cmd:", takže se prostory nepotkají.
        self._kw_cooldown: dict[tuple[str, int], float] = {}
        self._task: asyncio.Task | None = None
        self.sent = 0
        self.failed = 0

    # ------------------------------------------------------------------ #
    # Konfigurace
    # ------------------------------------------------------------------ #

    def _refresh(self) -> None:
        """
        Vyzvedne novou sekci ``messages`` po 60s pollu overlay.

        Levné: přepočítává se jen tehdy, když se pohnul čítač přenačtení
        konfigurační služby. Rozbitá služba (výpadek DB) nechá stávající
        konfiguraci být — reakce na klíčová slova nesmí přestat fungovat kvůli
        tomu, že je databáze na minutu pryč.
        """
        try:
            from bot.services.bot_config_service import get_config_service

            service = get_config_service()
            if service is None or service.reloads == self._reloads:
                return
            self._reloads = service.reloads
            self.cfg = normalize_messages_config(service.section("messages"))
            rules, problems = compile_keyword_rules(self.cfg["keywords"]["rules"])
            self._rules = rules
            self._rule_problems = problems
            cmds, cmd_problems = compile_command_rules(self.cfg["commands"]["rules"])
            self._cmds = cmds
            self._cmd_problems = cmd_problems
            for problem in (*problems, *cmd_problems):
                logger.warning("[Messages] %s", problem)
            self._kw_cooldown.clear()
        except Exception as e:  # pragma: no cover - defensive
            logger.warning("[Messages] přenačtení konfigurace selhalo (držím starou): %s", e)

    async def cog_load(self) -> None:
        try:
            await ScheduledMessagesQueries.ensure_schema(database_service.pool)
        except Exception as e:
            logger.error("[Messages] ensure_schema selhalo (nefatální): %s", e)
        try:
            from bot.services.bot_config_service import get_config_service

            service = get_config_service()
            if service is not None:
                service.register_defaults("messages", MESSAGES_DEFAULTS)
                await service.reload(force=True)
                self._refresh()
                logger.info("[Messages] sekce 'messages' zaregistrována (editovatelná z webu)")
                await self.migrate_legacy_autoroles(service)
        except Exception as e:
            logger.warning("[Messages] registrace konfigurace selhala (jedu na výchozím): %s", e)
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="scheduled-messages")

    async def cog_unload(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def migrate_legacy_autoroles(self, service: Any) -> bool:
        """
        Jednorázově slije starou tabulku `autorole_config` do konfigurace.

        Do téhle chvíle měly automatické role dva nezávislé zdroje a nový člen
        dostal jejich SOUČET (viz komentář u
        :func:`bot.utils.messages_config.merge_legacy_autoroles`). Po migraci
        je zdrojem pravdy jen sekce ``messages.autorole``.

        Průběh: přečti tabulku -> je-li v ní něco, zapiš sjednocení do overlay
        -> tabulku vyprázdni. Prázdná tabulka JE příznak „hotovo“, takže se
        migrace nemůže spustit podruhé a vzkřísit role, které admin mezitím
        z konfigurace smazal. Kdyby zápis do konfigurace selhal, tabulka se
        nemaže a zkusí se to při dalším startu.

        Nikdy nevyhazuje: bot musí nastartovat i s rozbitou databází.
        """
        pool = database_service.pool
        if pool is None or service is None:
            return False
        try:
            guild_id = int(getattr(getattr(self.bot, "config", None), "guild_id", 0) or 0)
        except (TypeError, ValueError):
            guild_id = 0
        if not guild_id:
            return False

        try:
            from bot.database.queries.onboarding_extras_queries import OnboardingExtrasQueries

            human = await OnboardingExtrasQueries.get_autoroles(pool, guild_id)
            bots = await OnboardingExtrasQueries.get_autoroles(pool, guild_id, for_bots=True)
        except Exception as e:
            logger.warning("[Messages] čtení staré tabulky autorolí selhalo: %s", e)
            return False

        patch = merge_legacy_autoroles(
            service.section("messages"), legacy_human=human, legacy_bot=bots
        )
        if patch is None:
            return False

        ok = await service.patch_section("messages", {"autorole": patch}, updated_by="bot:migrace")
        if not ok:
            logger.warning(
                "[Messages] migraci autorolí se nepodařilo zapsat, stará tabulka zůstává "
                "(zkusí se při dalším startu)"
            )
            return False

        try:
            await OnboardingExtrasQueries.set_autoroles(pool, guild_id, [])
            await OnboardingExtrasQueries.set_autoroles(pool, guild_id, [], for_bots=True)
        except Exception as e:
            # Konfigurace už je správně; nevyprázdněná tabulka jen znamená, že
            # se příště migrace zopakuje — a sjednocení je idempotentní.
            logger.warning("[Messages] starou tabulku autorolí se nepodařilo vyprázdnit: %s", e)

        self._refresh()
        logger.warning(
            "[Messages] automatické role sjednoceny do konfigurace: %d pro lidi, %d pro boty "
            "(dřív se rozdávaly ze dvou nezávislých seznamů)",
            len(patch.get("role_ids") or []),
            len(patch.get("bot_role_ids") or []),
        )
        return True

    # ------------------------------------------------------------------ #
    # Společné odesílání
    # ------------------------------------------------------------------ #

    async def _resolve_channel(self, channel_id: Any) -> Any:
        """Kanál podle id, nebo None. Nikdy nevyhazuje."""
        try:
            channel_id = int(channel_id)
        except (TypeError, ValueError):
            return None
        if channel_id <= 0:
            return None
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return channel if isinstance(channel, discord.abc.Messageable) else None

    async def send_payload(
        self,
        channel: Any,
        payload: Any,
        *,
        where: str,
        values: dict[str, str] | None = None,
        prefix: str | None = None,
    ) -> tuple[discord.Message | None, str | None, bool]:
        """
        Zvaliduje payload, dosadí proměnné a pošle.

        Vrací ``(zpráva, chyba, je_chyba_trvalá)``. Ten třetí prvek je důležitý
        pro plánované zprávy: vadný payload se sám neopraví, takže plán nemá
        smysl zkoušet znovu, kdežto výpadek Discordu za pět minut přejde.

        Pořadí je závazné: validace -> dosazení -> odeslání. Obráceně by se
        limity Discordu počítaly z „{server}“ místo z názvu serveru; viz
        komentář u :func:`bot.utils.variables.render_spec`.
        """
        spec, errors = validate_message_payload(payload, where=where)
        if spec is None:
            return None, describe_errors(errors), True
        spec = render_spec(spec, values)
        kwargs = message_kwargs(spec)
        if prefix:
            kwargs["content"] = f"{prefix}\n{kwargs['content']}" if kwargs["content"] else prefix
        if not kwargs["content"] and kwargs["embed"] is None:
            return None, "zpráva by byla prázdná", True
        try:
            if refuse_and_log(
                getattr(channel, "id", None), getattr(self.bot, "config", None), kdo="Zprávy z webu"
            ):
                return
            message = await channel.send(allowed_mentions=_MENTIONS, **kwargs)
        except discord.Forbidden:
            return None, f"chybí oprávnění psát do kanálu {getattr(channel, 'id', '?')}", False
        except discord.HTTPException as e:
            return None, f"Discord zprávu odmítl: {e.status} {e.text or e}"[:500], False
        return message, None, False

    def _member_values(
        self, member: discord.abc.User, guild: discord.Guild | None
    ) -> dict[str, str]:
        """
        Kontext proměnných pro zprávu o konkrétním člověku.

        `{role}` je tady jeho nejvyšší skutečná role (§6). Nováček, který má
        zatím jen `@everyone`, žádnou nemá — v takovém případě se hodnota
        NEDOSAZUJE a token zůstane doslova. Prázdný řetězec by z „Vítej mezi
        {role}“ udělal větu bez konce a nikdo by nepoznal, kde se to zlomilo.
        """
        return build_context(
            user=getattr(member, "mention", str(member)),
            server=guild.name if guild else None,
            member_count=(guild.member_count if guild else None),
            role=highest_role_name(getattr(member, "roles", None)),
        )

    # ------------------------------------------------------------------ #
    # Uvítání a rozloučení
    # ------------------------------------------------------------------ #

    def welcome_active(self) -> bool:
        """Má vlastní uvítačka přebít AI básničku z ``welcome_cog``?"""
        w = self.cfg["welcome"]
        return bool(w["enabled"] and w["channel_id"] and w["replaces_poem"])

    def goodbye_active(self) -> bool:
        g = self.cfg["goodbye"]
        return bool(g["enabled"] and g["channel_id"] and g["replaces_poem"])

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        self._refresh()
        await self._maybe_greet(member, "welcome")
        await self._maybe_autorole_on_join(member)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        self._refresh()
        await self._maybe_greet(member, "goodbye")

    async def _maybe_greet(self, member: discord.Member, kind: str) -> None:
        cfg = self.cfg[kind]
        if not cfg["enabled"] or member.bot:
            return
        channel = await self._resolve_channel(cfg["channel_id"])
        if channel is None:
            logger.warning("[Messages] %s: kanál %s není dostupný", kind, cfg["channel_id"])
            return

        values = self._member_values(member, member.guild)
        prefix = member.mention if kind == "welcome" and cfg.get("ping_user") else None
        _, error, _fatal = await self.send_payload(
            channel,
            cfg["payload"],
            where=f"msg-{kind}",
            values=values,
            prefix=prefix,
        )
        if error:
            self.failed += 1
            logger.warning("[Messages] %s se neodeslalo: %s", kind, error)
            return
        self.sent += 1

        if kind == "welcome" and cfg.get("dm"):
            # Zavřená DM je běžný stav, ne chyba — nikdo se o ní nemusí dozvědět.
            with contextlib.suppress(discord.HTTPException):
                await self.send_payload(
                    member, cfg["payload"], where="msg-welcome-dm", values=values
                )

    # ------------------------------------------------------------------ #
    # Automatické role
    # ------------------------------------------------------------------ #

    def _verified_role_ids(self, guild: discord.Guild) -> set[int]:
        """
        Role, které znamenají „ověřený člověk“.

        Když je seznam z webu prázdný, berou se role, které bot přiděluje sám
        po ověření přes CAS (student / vyučující / erasmus / absolvent). Web tak
        nemusí opisovat čtyři id, aby zapnul „až po ověření“.
        """
        explicit = set(self.cfg["autorole"]["verified_role_ids"])
        if explicit:
            return explicit
        config = getattr(self.bot, "config", None)
        out: set[int] = set()
        for attr in (
            "student_role_id",
            "teacher_role_id",
            "erasmus_role_id",
            "absolvent_role_id",
        ):
            rid = getattr(config, attr, 0) or 0
            if rid:
                out.add(int(rid))
        return out

    def autorole_ids_for(self, member: Any) -> list[int]:
        """
        Které role má tenhle příchozí dostat — jediné místo, kde se to rozhoduje.

        Lidé berou ``role_ids``, boti ``bot_role_ids``. ``skip_bots`` (výchozí
        true) znamená, že bot nedostane nic, i kdyby byl seznam pro boty plný —
        je to hlavní vypínač, ne filtr seznamu.
        """
        cfg = self.cfg["autorole"]
        if getattr(member, "bot", False):
            return [] if cfg["skip_bots"] else list(cfg["bot_role_ids"])
        return list(cfg["role_ids"])

    async def _grant_autoroles(
        self, member: discord.Member, reason: str, role_ids: list[int] | None = None
    ) -> None:
        cfg = self.cfg["autorole"]
        role_ids = self.autorole_ids_for(member) if role_ids is None else role_ids
        if not role_ids:
            return
        if cfg["delay_sec"]:
            await asyncio.sleep(min(int(cfg["delay_sec"]), 3600))
            # Za tu dobu mohl člověk odejít; `guild.get_member` je levná kontrola.
            if member.guild.get_member(member.id) is None:
                return

        me = member.guild.me
        held = {r.id for r in member.roles}
        roles: list[discord.Role] = []
        for rid in role_ids:
            role = member.guild.get_role(int(rid))
            if role is None or role.is_default() or role.managed or role.id in held:
                continue
            if me is not None and role >= me.top_role:
                logger.warning("[Messages] autorole %s je výš než bot, přeskakuji", role.id)
                continue
            roles.append(role)
        if not roles:
            return
        try:
            await member.add_roles(*roles, reason=reason)
        except discord.Forbidden:
            logger.warning("[Messages] chybí oprávnění přidělit autorole na %s", member.guild.id)
        except discord.HTTPException as e:
            logger.warning("[Messages] autorole selhaly: %s", e)

    async def _maybe_autorole_on_join(self, member: discord.Member) -> None:
        cfg = self.cfg["autorole"]
        if not cfg["enabled"]:
            return
        if cfg["verified_only"] and not member.bot:
            # „Až po ověření“ se týká lidí; bot se nikdy neověří, takže by mu
            # tahle volba roli sebrala nadobro.
            return
        await self._grant_autoroles(member, "Automatická role při vstupu (nastaveno z webu)")

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Varianta „až po ověření“: role se přidají, když člověk získá ověřovací roli."""
        self._refresh()
        cfg = self.cfg["autorole"]
        if not cfg["enabled"] or not cfg["verified_only"]:
            return
        if after.bot and cfg["skip_bots"]:
            return
        gained = {r.id for r in after.roles} - {r.id for r in before.roles}
        if not gained or not (gained & self._verified_role_ids(after.guild)):
            return
        await self._grant_autoroles(after, "Automatická role po ověření (nastaveno z webu)")

    # ------------------------------------------------------------------ #
    # Klíčová slova
    # ------------------------------------------------------------------ #

    def _cooldown_ok(self, rule_id: str, channel_id: int, cooldown: int, now: float) -> bool:
        if cooldown <= 0:
            return True
        key = (rule_id, channel_id)
        # Sentinel musí být None, ne 0.0. `now` je `time.monotonic()`, jehož
        # počátek je libovolný — na Linuxu je to čas od startu stroje. Krátce po
        # bootu je tedy `now` menší než cooldown a porovnání `now - 0.0 <
        # cooldown` vyjde True i pro pravidlo, které se nikdy nepoužilo: bot by
        # prvních 60 s po startu hostitele tiše polykal všechny příkazy.
        # (Odhaleno 2026-08-02 na čerstvě nabootovaném CI runneru.)
        last = self._kw_cooldown.get(key)
        if last is not None and now - last < cooldown:
            return False
        self._kw_cooldown[key] = now
        # Slovník je omezený počtem pravidel krát počtem kanálů; kdyby přesto narostl,
        # zahodíme nejstarší polovinu, ať nedrží paměť donekonečna.
        if len(self._kw_cooldown) > 5000:
            stale = sorted(self._kw_cooldown.items(), key=lambda kv: kv[1])[:2500]
            for old_key, _ in stale:
                self._kw_cooldown.pop(old_key, None)
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        self._refresh()
        me = getattr(self.bot, "user", None)
        if message.guild is None or (me is not None and message.author.id == me.id):
            return

        # Příkazy PŘED klíčovými slovy: „!wifi heslo" je vědomé zavolání a
        # nesmí ho přebít pravidlo, které náhodou sedí na slovo „wifi".
        if await self._maybe_command(message):
            return

        if not self.cfg["keywords"]["enabled"] or not self._rules:
            return

        channel_id = message.channel.id
        now = time.monotonic()
        for rule in self._rules:
            if not rule_applies(rule, channel_id=channel_id, author_is_bot=message.author.bot):
                continue
            if not rule_matches(rule, message.content or ""):
                continue
            if not self._cooldown_ok(rule["id"], channel_id, rule["cooldown_sec"], now):
                continue
            await self._run_rule(rule, message)
            # Jedna zpráva spustí nejvýš JEDNO pravidlo. Tři pravidla, která
            # sedí na tutéž větu, by jinak vypadala jako bot, co spamuje.
            break

    # ------------------------------------------------------------------ #
    # Vlastní příkazy
    # ------------------------------------------------------------------ #

    async def _maybe_command(self, message: discord.Message) -> bool:
        """
        Zkusí zprávu přečíst jako vlastní příkaz. True = zpráva je vyřízená
        (i throttlovaný příkaz — klíčová slova na ní už nemají co dělat).
        """
        cfg = self.cfg["commands"]
        if not cfg["enabled"] or not self._cmds:
            return False
        parsed = parse_command_invocation(message.content, cfg["prefix"])
        if parsed is None:
            return False
        name, args = parsed
        rule = self._cmds.get(name)
        if rule is None:
            # Cizí prefix-příkaz (jiný bot, překlep). Není náš — klíčová slova
            # na něm smí běžet dál, proto False.
            return False
        if not rule_applies(rule, channel_id=message.channel.id, author_is_bot=message.author.bot):
            return False
        if not self._cooldown_ok(
            f"cmd:{rule['id']}", message.channel.id, rule["cooldown_sec"], time.monotonic()
        ):
            return True
        await self._run_command(rule, message, args)
        return True

    async def _run_command(self, rule: dict[str, Any], message: discord.Message, args: str) -> None:
        values = self._member_values(message.author, message.guild)
        if args:
            # `{args}` = zbytek zprávy za jménem příkazu. Bez argumentů se
            # NEDOSAZUJE nic a token zůstane doslova — viditelná nápověda, že
            # příkaz něco čekal (stejná politika jako u ostatních proměnných).
            values = {**values, "args": args}
        spec = render_spec(rule["reply"], values)
        kwargs = message_kwargs(spec)

        if rule["delete_invocation"]:
            with contextlib.suppress(discord.HTTPException):
                await message.delete()

        target = message.author if rule["dm"] else message.channel
        try:
            await target.send(allowed_mentions=_MENTIONS, **kwargs)
            self.sent += 1
        except discord.Forbidden:
            # U DM běžný stav (zavřené zprávy); v kanálu chybějící právo.
            self.failed += 1
            logger.warning("[Messages] příkaz %s: nemám kam odpovědět (Forbidden)", rule["id"])
        except discord.HTTPException as e:
            self.failed += 1
            logger.warning("[Messages] příkaz %s selhal: %s", rule["id"], e)

    async def _run_rule(self, rule: dict[str, Any], message: discord.Message) -> None:
        if rule.get("reaction"):
            with contextlib.suppress(discord.HTTPException, TypeError, ValueError):
                await message.add_reaction(rule["reaction"])
        if rule.get("delete_message"):
            with contextlib.suppress(discord.HTTPException):
                await message.delete()
        if rule.get("reply"):
            values = self._member_values(message.author, message.guild)
            spec = render_spec(rule["reply"], values)
            kwargs = message_kwargs(spec)
            try:
                await message.channel.send(allowed_mentions=_MENTIONS, **kwargs)
                self.sent += 1
            except discord.HTTPException as e:
                self.failed += 1
                logger.warning("[Messages] odpověď pravidla %s selhala: %s", rule["id"], e)

    # ------------------------------------------------------------------ #
    # Plánované a opakované zprávy
    # ------------------------------------------------------------------ #

    async def _loop(self) -> None:
        """Nikdy neumře: každá iterace je obalená, zrušení propadne dál."""
        while True:
            try:
                await asyncio.sleep(SCHEDULE_INTERVAL_S)
                await self.process_due()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[Messages] smyčka plánovaných zpráv selhala (ignoruji): %s", e)

    async def process_due(self) -> int:
        """Jeden průchod splatnými plány. Vrací, kolik jich bylo odesláno."""
        pool = database_service.pool
        if pool is None:
            return 0
        rows = await ScheduledMessagesQueries.fetch_active(pool, limit=SCHEDULE_BATCH)
        now = datetime.now(UTC)
        sent = 0
        for row in rows:
            try:
                if await self.handle_scheduled(row, now):
                    sent += 1
            except Exception as e:  # pragma: no cover - defensive
                logger.warning("[Messages] plán %s spadl: %s", row.get("id"), e)
        return sent

    async def handle_scheduled(self, row: dict[str, Any], now: datetime) -> bool:
        """
        Jeden řádek `scheduled_messages`. Vrací True, když se opravdu odeslalo.

        Tři stavy, které se nesmí splést:
          * `next_run_at IS NULL` — web plán změnil, je potřeba ho přepočítat.
            V TOMHLE průchodu se neposílá (kromě jednorázové zprávy, jejíž
            termín už uplynul) — jinak by uložení plánu bylo zároveň odeslání.
          * termín v budoucnu — nic, jen se zapíše.
          * termín v minulosti — posílá se.
        """
        pool = database_service.pool
        row_id = int(row["id"])
        kind = str(row.get("schedule_kind") or "once")

        if is_stale_once(
            kind=kind, run_at=row.get("run_at"), last_run_at=row.get("last_run_at"), now=now
        ):
            await ScheduledMessagesQueries.mark_failed(
                pool,
                row_id,
                "Termín jednorázové zprávy uplynul o víc než 24 hodin, plán jsem vypnul. "
                "Nastav nový čas a zapni ho znovu.",
                next_run_at=None,
                disable=True,
            )
            return False

        planned, error = plan_next_run(
            kind=kind,
            now=now,
            run_at=row.get("run_at"),
            cron_expr=row.get("cron_expr"),
            interval_min=row.get("interval_min"),
            last_run_at=row.get("last_run_at"),
        )
        if error:
            # Neproveditelný plán se vypíná, ne opakuje. Chyba je česky a web ji
            # ukáže u řádku.
            await ScheduledMessagesQueries.mark_failed(
                pool, row_id, error, next_run_at=None, disable=True
            )
            return False

        due_at = row.get("next_run_at")
        if due_at is None:
            await ScheduledMessagesQueries.set_next_run(pool, row_id, planned)
            # Jednorázová zpráva s termínem v minulosti (a v toleranci) se pošle
            # hned; u ostatních se čeká na vypočítaný termín.
            if planned is None or planned > now:
                return False
            due_at = planned
        if due_at > now:
            return False

        channel = await self._resolve_channel(row.get("channel_id"))
        if channel is None:
            await ScheduledMessagesQueries.mark_failed(
                pool,
                row_id,
                f"Kanál {row.get('channel_id')} neexistuje nebo do něj bot nevidí.",
                next_run_at=planned,
            )
            return False

        guild = getattr(channel, "guild", None)
        values = build_context(
            server=getattr(guild, "name", None),
            member_count=getattr(guild, "member_count", None),
        )
        _, send_error, fatal = await self.send_payload(
            channel, row.get("payload"), where=f"sched-{row_id}", values=values
        )
        if send_error:
            self.failed += 1
            # Vadný payload se sám neopraví -> plán se vypíná. Selhání na straně
            # Discordu (výpadek, oprávnění) se jen zapíše a zkusí se příště.
            await ScheduledMessagesQueries.mark_failed(
                pool, row_id, send_error, next_run_at=None if fatal else planned, disable=fatal
            )
            return False

        after, next_error = plan_next_run(
            kind=kind,
            now=now,
            run_at=row.get("run_at"),
            cron_expr=row.get("cron_expr"),
            interval_min=row.get("interval_min"),
            last_run_at=now,
        )
        await ScheduledMessagesQueries.mark_sent(
            pool,
            row_id,
            sent_at=now,
            next_run_at=None if next_error else after,
            disable=(kind == "once"),
        )
        self.sent += 1
        return True

    # ------------------------------------------------------------------ #

    def stats(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "failed": self.failed,
            "keyword_rules": len(self._rules),
            "keyword_problems": len(self._rule_problems),
            "command_rules": len(self._cmds),
            "command_problems": len(self._cmd_problems),
            "welcome": bool(self.cfg["welcome"]["enabled"]),
            "goodbye": bool(self.cfg["goodbye"]["enabled"]),
            "autorole": bool(self.cfg["autorole"]["enabled"]),
            "commands": bool(self.cfg["commands"]["enabled"]),
        }


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MessagesCog(bot))
