# bot/cogs/diagnostics_cog.py
#
# DiagnosticsCog (W6 — testovací / self-check příkazy).
#
# Příkazy jsou omezené na testery (config `tester_ids`) + adminy / Manage Server.
# Výstupy jsou české embedy. Vše je graceful — když komponenta chybí, vrátí ❌
# s důvodem a NEshodí bota.
#
#   * !selftest  (+ /diag selftest) — smoke test: DB ping, AI service, moderace,
#                                  webserver health, počet cogů a slash příkazů.
#   * !modtest <text> (+ /diag modtest) — protáhne text moderační klasifikací
#                                  (rule + AI) a UKÁŽE výsledek BEZ akce (dry-run).
#   * !authtest (+ /diag authtest) — vygeneruje testovací CAS login URL a ověří
#                                  dosažitelnost webserver /health.
#   * !aitest <dotaz> (+ /diag aitest) — pošle dotaz AI chatu a vrátí odpověď + tokeny.
#
# Slash příkazy jsou seskupené pod /diag (CLASS-LEVEL app_commands.Group,
# guild_only + default_permissions(manage_guild)). Registraci/sync NEřeší cog —
# skupina se přidá automaticky přes cog a centrální guild-only sync je v main.
# Prefix `!` varianty zůstávají pro pohodlí.
from __future__ import annotations

import logging
import time
from typing import Any

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from ..services.logging_service import LogLevel

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Pure, dependency-free helpers (testovatelné bez Discordu/DB).
# --------------------------------------------------------------------------- #

# Pořadí komponent v self-test reportu (stabilní výstup).
SELFTEST_COMPONENTS: list[str] = [
    "database",
    "ai_service",
    "moderation",
    "webserver",
    "cogs",
    "slash_commands",
    "key_cogs",
]

# České popisky komponent pro embed.
COMPONENT_LABELS: dict[str, str] = {
    "database": "Databáze (pool SELECT 1)",
    "ai_service": "AI služba (Groq)",
    "moderation": "Moderace",
    "webserver": "Webserver /health",
    "cogs": "Načtené cogy",
    "slash_commands": "Slash příkazy",
    "key_cogs": "Klíčové cogy",
}

# Cogy, které u zdravého bota musí být načtené (jména tříd).
REQUIRED_COGS: list[str] = [
    "HealthCog",
    "DiagnosticsCog",
    "AdminCog",
    "AICog",
]


def evaluate_required_cogs(
    loaded: list[str] | set[str], required: list[str] | None = None
) -> tuple[bool, str]:
    """
    Porovná načtené cogy proti seznamu povinných.

    Vrací (vse_ok, detail). `vse_ok` je True, jen když nechybí žádný povinný cog.
    Detail je česká hláška vhodná do reportu.
    """
    req = list(required) if required is not None else REQUIRED_COGS
    loaded_set = set(loaded)
    missing = [c for c in req if c not in loaded_set]
    if not missing:
        return True, f"vše přítomno ({len(req)}/{len(req)})"
    return False, f"chybí: {', '.join(missing)}"


def status_icon(ok: bool | None) -> str:
    """✅ pro True, ❌ pro False, ⚠️ pro None (neznámo / nedostupné)."""
    if ok is True:
        return "✅"
    if ok is False:
        return "❌"
    return "⚠️"


def format_component_line(name: str, ok: bool | None, detail: str = "") -> str:
    """Jeden řádek reportu: '✅ Databáze (pool SELECT 1) — ok'."""
    label = COMPONENT_LABELS.get(name, name)
    line = f"{status_icon(ok)} **{label}**"
    if detail:
        line += f" — {detail}"
    return line


def build_selftest_report(results: dict[str, tuple[bool | None, str]]) -> tuple[str, bool]:
    """
    Z dílčích výsledků složí textový report a celkový verdikt.

    `results` mapuje klíč komponenty -> (ok, detail).
    Vrací (text_reportu, vse_ok). `vse_ok` je False, jakmile je některá
    komponenta False (None = nedostupné se nepočítá jako selhání).
    """
    lines: list[str] = []
    all_ok = True
    # Nejdřív známé komponenty v pevném pořadí, pak případné extra klíče.
    ordered = SELFTEST_COMPONENTS + [k for k in results if k not in SELFTEST_COMPONENTS]
    for key in ordered:
        if key not in results:
            continue
        ok, detail = results[key]
        if ok is False:
            all_ok = False
        lines.append(format_component_line(key, ok, detail))
    return "\n".join(lines), all_ok


def summarize_moderation(
    suspicion_score: int,
    violations: list[str],
    ai_result: dict[str, Any] | None,
    dry_run: bool,
    ai_threshold: float,
) -> dict[str, Any]:
    """
    Sloučí rule-based a AI verdikt do přehledu pro !modtest.

    Vrací slovník s: categories, severity, confidence, would_act, action, dry_run.
    `would_act` je teoretická akce (kterou by bot udělal, kdyby NEbyl dry-run).
    """
    categories: list[str] = list(violations)
    severity = "low"
    confidence = 0.0
    ai_appropriate = True

    if ai_result:
        ai_appropriate = bool(ai_result.get("is_appropriate", True))
        try:
            confidence = float(ai_result.get("confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0  # nečíselná confidence z AI -> bezpečná nula
        severity = str(ai_result.get("severity", "low") or "low")
        for c in ai_result.get("categories", []) or ai_result.get("violations", []) or []:
            if c not in categories:
                categories.append(str(c))

    # Rozhodovací logika (jen NÁHLED — nic se neprovádí):
    rule_hit = suspicion_score > 0 or bool(violations)
    ai_hit = (not ai_appropriate) and confidence >= ai_threshold

    if ai_hit and severity in ("high", "critical"):
        action = "ban/kick (vysoká závažnost)"
        would_act = True
    elif ai_hit or (rule_hit and severity == "medium"):
        action = "timeout / smazání zprávy"
        would_act = True
    elif rule_hit:
        action = "varování / smazání zprávy"
        would_act = True
    else:
        action = "žádná akce"
        would_act = False

    return {
        "categories": categories,
        "severity": severity,
        "confidence": confidence,
        "rule_score": suspicion_score,
        "would_act": would_act,
        "action": action,
        "dry_run": dry_run,
    }


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class DiagnosticsCog(commands.Cog):
    """Testovací a self-check příkazy (jen pro testery / adminy)."""

    # CLASS-LEVEL skupina slash příkazů /diag (staff/tester).
    # guild_only + Manage Server jako primární gate; interní _is_authorized
    # (tester_ids / admin / moderator) je druhá pojistka.
    diag = app_commands.Group(
        name="diag",
        description="Diagnostika (staff/tester)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        cfg = getattr(bot, "config", None)
        self.tester_ids: set[int] = set(getattr(cfg, "tester_ids", []) or [])
        self.admin_role_id = int(getattr(cfg, "admin_role_id", 0) or 0)
        self.moderator_role_id = int(getattr(cfg, "moderator_role_id", 0) or 0)
        self.mod_dry_run = bool(getattr(cfg, "mod_dry_run", True))
        self.ai_threshold = float(getattr(cfg, "mod_ai_confidence_threshold", 0.85) or 0.85)

    # Pozn.: slash příkazy jsou v class-level skupině `diag` a registrují se
    # automaticky s cogem; centrální guild-only sync je v main. Žádný
    # tree.add_command/sync zde není potřeba.

    # ----------------------------------------------------------- authorization #
    def _is_authorized(self, user: discord.abc.User | discord.Member) -> bool:
        """Tester ID, admin role, moderator role nebo Manage Server."""
        if int(user.id) in self.tester_ids:
            return True
        if isinstance(user, discord.Member):
            perms = user.guild_permissions
            if perms.manage_guild or perms.administrator:
                return True
            wanted = {self.admin_role_id, self.moderator_role_id} - {0}
            if any(r.id in wanted for r in user.roles):
                return True
        return False

    async def _deny_ctx(self, ctx: commands.Context) -> None:
        await ctx.send("⛔ Tento příkaz je jen pro testery a adminy.")

    async def _deny_itx(self, itx: Interaction) -> None:
        await itx.response.send_message(
            "⛔ Tento příkaz je jen pro testery a adminy.", ephemeral=True
        )

    # ============================================================== SELFTEST #
    async def _run_selftest(self) -> tuple[str, bool]:
        """Spustí smoke test a vrátí (report_text, vse_ok)."""
        results: dict[str, tuple[bool | None, str]] = {}

        # 1) DB ping
        try:
            from bot.database.database_service import database_service

            pool = getattr(database_service, "pool", None)
            if pool is None:
                results["database"] = (False, "pool není inicializován")
            else:
                t0 = time.monotonic()
                async with pool.acquire() as conn:
                    val = await conn.fetchval("SELECT 1")
                ms = (time.monotonic() - t0) * 1000
                results["database"] = (val == 1, f"SELECT 1 → {val} ({ms:.0f} ms)")
        except Exception as e:  # noqa: BLE001
            results["database"] = (False, f"chyba: {e}")

        # 2) AI service
        try:
            from bot.utils.ai_helper import get_ai_service

            svc = get_ai_service()
            if svc is None:
                results["ai_service"] = (None, "služba neinicializována")
            else:
                has_key = bool(getattr(svc, "groq_api_key", ""))
                model = getattr(svc, "default_model", "?")
                results["ai_service"] = (
                    has_key,
                    f"model `{model}`" + ("" if has_key else " (chybí API klíč)"),
                )
        except Exception as e:  # noqa: BLE001
            results["ai_service"] = (False, f"chyba: {e}")

        # 3) Moderace
        try:
            mod = getattr(self.bot, "moderation_service", None)
            if mod is None:
                results["moderation"] = (False, "moderation_service není na botu")
            else:
                enabled = bool(getattr(mod, "config", {}).get("enabled", True))
                cats = len(getattr(mod, "config", {}).get("bad_words", {}))
                results["moderation"] = (
                    enabled,
                    f"{'aktivní' if enabled else 'vypnutá'}, kategorií: {cats}",
                )
        except Exception as e:  # noqa: BLE001
            results["moderation"] = (False, f"chyba: {e}")

        # 4) Webserver /health
        web_ok, web_detail = await self._check_webserver_health()
        results["webserver"] = (web_ok, web_detail)

        # 5) Počet cogů
        try:
            n = len(self.bot.cogs)
            results["cogs"] = (n > 0, f"{n} načteno")
        except Exception as e:  # noqa: BLE001
            results["cogs"] = (False, f"chyba: {e}")

        # 6) Počet slash příkazů (guildu)
        try:
            gobj = discord.Object(id=self.bot.config.guild_id)
            cmds = self.bot.tree.get_commands(guild=gobj)
            n = len(cmds)
            results["slash_commands"] = (True, f"{n} registrováno (guild)")
        except Exception as e:  # noqa: BLE001
            results["slash_commands"] = (None, f"nelze zjistit: {e}")

        # 7) Klíčové cogy (Health, Diagnostics, Admin, AI) jsou načtené?
        try:
            loaded = list(self.bot.cogs.keys())
            results["key_cogs"] = evaluate_required_cogs(loaded)
        except Exception as e:  # noqa: BLE001
            results["key_cogs"] = (None, f"nelze zjistit: {e}")

        return build_selftest_report(results)

    async def _check_webserver_health(self) -> tuple[bool | None, str]:
        """Ověří dosažitelnost webserver /health endpointu (lokálně)."""
        web = getattr(self.bot, "web_server", None)
        if web is None:
            return (None, "web_server není na botu")
        host = getattr(web, "host", "0.0.0.0") or "0.0.0.0"
        port = getattr(web, "port", 80)
        # 0.0.0.0 nelze klientsky volat — použij loopback.
        connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        url = f"http://{connect_host}:{port}/health"
        try:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=4)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    ok = resp.status == 200
                    return (ok, f"GET {url} → HTTP {resp.status}")
        except Exception as e:  # noqa: BLE001
            return (False, f"{url} nedostupný: {e}")

    def _selftest_embed(self, report: str, all_ok: bool) -> discord.Embed:
        level = LogLevel.SUCCESS if all_ok else LogLevel.WARNING
        color, emoji = level.value
        embed = discord.Embed(
            title=f"{emoji} Self-test {'OK' if all_ok else 'se zjištěními'}",
            description=report or "—",
            color=color,
        )
        embed.set_footer(text="Diagnostics • selftest")
        return embed

    @commands.command(name="selftest")
    async def selftest_prefix(self, ctx: commands.Context) -> None:
        if not self._is_authorized(ctx.author):
            return await self._deny_ctx(ctx)
        report, all_ok = await self._run_selftest()
        await ctx.send(embed=self._selftest_embed(report, all_ok))

    @diag.command(name="selftest", description="Smoke test komponent bota.")
    async def selftest_slash(self, itx: Interaction) -> None:
        if not self._is_authorized(itx.user):
            return await self._deny_itx(itx)
        await itx.response.defer(ephemeral=True, thinking=True)
        report, all_ok = await self._run_selftest()
        await itx.followup.send(embed=self._selftest_embed(report, all_ok), ephemeral=True)

    # =============================================================== MODTEST #
    async def _run_modtest(self, text: str) -> discord.Embed:
        """Protáhne text moderací (rule + AI) a vrátí náhledový embed."""
        # Rule-based
        suspicion = 0
        violations: list[str] = []
        try:
            mod = getattr(self.bot, "moderation_service", None)
            if mod is not None and hasattr(mod, "analyze_text"):
                suspicion, violations = mod.analyze_text(text)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[Diagnostics] rule analyze failed: {e}")

        # AI moderace (volitelná)
        ai_result: dict[str, Any] | None = None
        try:
            from bot.utils.ai_helper import get_ai_service, moderate_message

            if get_ai_service() is not None:
                ai_result = await moderate_message(text)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[Diagnostics] AI moderate failed: {e}")

        summary = summarize_moderation(
            suspicion_score=suspicion,
            violations=violations,
            ai_result=ai_result,
            dry_run=self.mod_dry_run,
            ai_threshold=self.ai_threshold,
        )

        level = LogLevel.WARNING if summary["would_act"] else LogLevel.SUCCESS
        color, emoji = level.value
        embed = discord.Embed(
            title=f"{emoji} Moderační náhled (dry-run)",
            description=f"Vstup: ```{text[:500]}```",
            color=color,
        )
        cats = ", ".join(summary["categories"]) if summary["categories"] else "—"
        embed.add_field(name="Kategorie", value=cats[:1024], inline=False)
        embed.add_field(name="Závažnost", value=str(summary["severity"]), inline=True)
        embed.add_field(name="Confidence (AI)", value=f"{summary['confidence']:.2f}", inline=True)
        embed.add_field(name="Rule score", value=str(summary["rule_score"]), inline=True)
        embed.add_field(
            name="Teoretická akce",
            value=("⚠️ " if summary["would_act"] else "") + summary["action"],
            inline=False,
        )
        embed.add_field(
            name="Provedeno?",
            value="❌ NE (jen náhled" + (", MOD_DRY_RUN aktivní)" if summary["dry_run"] else ")"),
            inline=False,
        )
        embed.add_field(
            name="AI dostupné",
            value="✅ ano" if ai_result is not None else "⚠️ ne (jen rule-based)",
            inline=True,
        )
        embed.set_footer(text="Diagnostics • modtest")
        return embed

    @commands.command(name="modtest")
    async def modtest_prefix(self, ctx: commands.Context, *, text: str = "") -> None:
        if not self._is_authorized(ctx.author):
            return await self._deny_ctx(ctx)
        if not text.strip():
            return await ctx.send("Použití: `!modtest <text>`")
        await ctx.send(embed=await self._run_modtest(text))

    @diag.command(
        name="modtest", description="Náhled moderační klasifikace bez provedení akce."
    )
    @app_commands.describe(text="Text k otestování")
    async def modtest_slash(self, itx: Interaction, text: str) -> None:
        if not self._is_authorized(itx.user):
            return await self._deny_itx(itx)
        await itx.response.defer(ephemeral=True, thinking=True)
        await itx.followup.send(embed=await self._run_modtest(text), ephemeral=True)

    # =============================================================== AUTHTEST #
    async def _run_authtest(self, user_id: int) -> discord.Embed:
        """Vygeneruje testovací CAS login URL a ověří webserver /health."""
        auth = getattr(self.bot, "auth_service", None)
        embed = discord.Embed(title="🔒 Auth test", color=LogLevel.AUTH.value[0])

        # CAS login URL
        if auth is None or not hasattr(auth, "generate_cas_login_url"):
            embed.add_field(name="CAS URL", value="❌ auth_service nedostupný", inline=False)
        else:
            try:
                url = auth.generate_cas_login_url(str(user_id))
                embed.add_field(
                    name="CAS login URL",
                    value=f"✅ vygenerováno\n`{url[:1000]}`",
                    inline=False,
                )
            except Exception as e:  # noqa: BLE001
                embed.add_field(name="CAS URL", value=f"❌ chyba: {e}", inline=False)

        # Webserver /health
        web_ok, web_detail = await self._check_webserver_health()
        embed.add_field(
            name="Webserver /health",
            value=f"{status_icon(web_ok)} {web_detail}",
            inline=False,
        )
        embed.set_footer(text="Diagnostics • authtest")
        return embed

    @commands.command(name="authtest")
    async def authtest_prefix(self, ctx: commands.Context) -> None:
        if not self._is_authorized(ctx.author):
            return await self._deny_ctx(ctx)
        await ctx.send(embed=await self._run_authtest(ctx.author.id))

    @diag.command(name="authtest", description="Vygeneruje testovací CAS login URL a ověří /health.")
    async def authtest_slash(self, itx: Interaction) -> None:
        if not self._is_authorized(itx.user):
            return await self._deny_itx(itx)
        await itx.response.defer(ephemeral=True, thinking=True)
        await itx.followup.send(embed=await self._run_authtest(itx.user.id), ephemeral=True)

    # ================================================================ AITEST #
    async def _run_aitest(self, dotaz: str) -> discord.Embed:
        from bot.utils.ai_helper import get_ai_service

        svc = get_ai_service()
        if svc is None:
            return discord.Embed(
                title="❌ AI test",
                description="AI služba není inicializována.",
                color=LogLevel.ERROR.value[0],
            )
        try:
            result = await svc.generate_response(
                messages=[{"role": "user", "content": dotaz}],
                max_tokens=getattr(svc, "CHAT_MAX_TOKENS", 400),
                temperature=0.7,
                purpose="chat",
            )
            content = result.get("content", "") if isinstance(result, dict) else str(result)
            usage = result.get("usage", {}) if isinstance(result, dict) else {}
            model = result.get("model") if isinstance(result, dict) else None

            embed = discord.Embed(
                title="🤖 AI test",
                description=content[:2000] or "(prázdná odpověď)",
                color=LogLevel.SUCCESS.value[0],
            )
            embed.add_field(
                name="Tokeny",
                value=(
                    f"{usage.get('total_tokens', 0)} "
                    f"({usage.get('prompt_tokens', 0)} + {usage.get('completion_tokens', 0)})"
                ),
                inline=True,
            )
            if model:
                embed.add_field(name="Model", value=f"`{model}`", inline=True)

            # Měsíční spotřeba (pokud je usage service).
            usage_svc = getattr(self.bot, "groq_usage_service", None)
            if usage_svc is not None:
                try:
                    spend = await usage_svc.month_spend_usd()
                    embed.add_field(name="Měsíční spend", value=f"${spend:.4f}", inline=True)
                except Exception:  # noqa: BLE001
                    pass
            embed.set_footer(text="Diagnostics • aitest")
            return embed
        except Exception as e:  # noqa: BLE001
            return discord.Embed(
                title="❌ AI test selhal",
                description=f"Chyba: {e}",
                color=LogLevel.ERROR.value[0],
            )

    @commands.command(name="aitest")
    async def aitest_prefix(self, ctx: commands.Context, *, dotaz: str = "") -> None:
        if not self._is_authorized(ctx.author):
            return await self._deny_ctx(ctx)
        if not dotaz.strip():
            return await ctx.send("Použití: `!aitest <dotaz>`")
        await ctx.send(embed=await self._run_aitest(dotaz))

    @diag.command(name="aitest", description="Pošle dotaz AI chatu a vrátí odpověď + tokeny.")
    @app_commands.describe(dotaz="Dotaz pro AI")
    async def aitest_slash(self, itx: Interaction, dotaz: str) -> None:
        if not self._is_authorized(itx.user):
            return await self._deny_itx(itx)
        await itx.response.defer(ephemeral=True, thinking=True)
        await itx.followup.send(embed=await self._run_aitest(dotaz), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DiagnosticsCog(bot))
