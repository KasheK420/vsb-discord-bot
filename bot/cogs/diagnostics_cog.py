# bot/cogs/diagnostics_cog.py
#
# DiagnosticsCog (W6 — test / self-check commands).
#
# Commands are restricted to testers (config `tester_ids`) + admins / Manage Server.
# Output is Czech embeds. Everything is graceful — when a component is missing, it
# returns ❌ with a reason and does NOT crash the bot.
#
#   * !selftest  (+ /diag selftest) — smoke test: DB ping, AI service, moderation,
#                                  webserver health, cog and slash command counts.
#   * !modtest <text> (+ /diag modtest) — runs text through moderation classification
#                                  (rule + AI) and SHOWS the result WITHOUT acting (dry-run).
#   * !authtest (+ /diag authtest) — generates a test CAS login URL and checks that
#                                  webserver /health is reachable.
#   * !aitest <dotaz> (+ /diag aitest) — sends a query to the AI chat and returns the
#                                  reply + tokens.
#
# Slash commands are grouped under /diag (CLASS-LEVEL app_commands.Group,
# guild_only + default_permissions(manage_guild)). The cog does NOT handle
# registration/sync — the group is added automatically via the cog and the central
# guild-only sync is in main. The `!` prefix variants remain for convenience.
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord import Interaction, app_commands
from discord.ext import commands

from ..services.logging_service import LogLevel

logger = logging.getLogger(__name__)

# Fictional, deterministic test identities used by /diag functest. They are far
# outside any real Discord snowflake range (real IDs are positive ~10^17..10^19,
# these are tiny) so they can never collide with a live user, and every row we
# create with them is cleaned up at the end of the battery. Two distinct ids are
# needed for the points-transfer atomicity check.
FUNCTEST_USER_A = 1
FUNCTEST_USER_B = 2


# --------------------------------------------------------------------------- #
# Pure, dependency-free helpers (testable without Discord/DB).
# --------------------------------------------------------------------------- #

# Component order in the self-test report (stable output).
SELFTEST_COMPONENTS: list[str] = [
    "database",
    "ai_service",
    "moderation",
    "webserver",
    "cogs",
    "slash_commands",
    "key_cogs",
]

# Czech component labels for the embed.
COMPONENT_LABELS: dict[str, str] = {
    "database": "Databáze (pool SELECT 1)",
    "ai_service": "AI služba (Claude / Groq)",
    "moderation": "Moderace",
    "webserver": "Webserver /health",
    "cogs": "Načtené cogy",
    "slash_commands": "Slash příkazy",
    "key_cogs": "Klíčové cogy",
}

# Cogs that must be loaded in a healthy bot (class names).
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
    Compare loaded cogs against the list of required ones.

    Returns (vse_ok, detail). `vse_ok` is True only when no required cog is missing.
    The detail is a Czech message suitable for the report.
    """
    req = list(required) if required is not None else REQUIRED_COGS
    loaded_set = set(loaded)
    missing = [c for c in req if c not in loaded_set]
    if not missing:
        return True, f"vše přítomno ({len(req)}/{len(req)})"
    return False, f"chybí: {', '.join(missing)}"


def status_icon(ok: bool | None) -> str:
    """✅ for True, ❌ for False, ⚠️ for None (unknown / unavailable)."""
    if ok is True:
        return "✅"
    if ok is False:
        return "❌"
    return "⚠️"


def format_component_line(name: str, ok: bool | None, detail: str = "") -> str:
    """One report line: '✅ Databáze (pool SELECT 1) — ok'."""
    label = COMPONENT_LABELS.get(name, name)
    line = f"{status_icon(ok)} **{label}**"
    if detail:
        line += f" — {detail}"
    return line


def build_selftest_report(results: dict[str, tuple[bool | None, str]]) -> tuple[str, bool]:
    """
    Compose a text report and an overall verdict from partial results.

    `results` maps component key -> (ok, detail).
    Returns (text_reportu, vse_ok). `vse_ok` is False as soon as any component
    is False (None = unavailable does not count as a failure).
    """
    lines: list[str] = []
    all_ok = True
    # Known components first in a fixed order, then any extra keys.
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
    Merge the rule-based and AI verdicts into an overview for !modtest.

    Returns a dict with: categories, severity, confidence, would_act, action, dry_run.
    `would_act` is the theoretical action (what the bot would do if it were NOT a dry-run).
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
            confidence = 0.0  # non-numeric confidence from the AI -> safe zero
        severity = str(ai_result.get("severity", "low") or "low")
        for c in ai_result.get("categories", []) or ai_result.get("violations", []) or []:
            if c not in categories:
                categories.append(str(c))

    # Decision logic (PREVIEW only — nothing is executed):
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
# Pure helpers for /diag functest (the deep functional battery).
#
# A functest run is a list of CheckResult records. The aggregation / report
# composition is intentionally pure so it can be unit-tested without Discord or a
# database; the cog methods only fill in the `ok`/`detail` by exercising the real
# services and then hand the list to these helpers.
# --------------------------------------------------------------------------- #

# Stable order + Czech labels for the functional checks.
FUNCTEST_CHECKS: list[tuple[str, str]] = [
    ("db_roundtrip", "DB roundtrip (XP zápis/čtení)"),
    ("moderation", "Moderace – klasifikace (PII bezpečnost)"),
    ("ai_chat", "AI chat (skutečný provider)"),
    ("economy_transfer", "Economy transfer (atomicita)"),
    ("crud", "CRUD (poll / tag)"),
    ("self_role_panel", "Reaction/self-role panel"),
    ("temprole", "Temprole expirace (reaper)"),
    ("webserver", "Webserver /health"),
    ("groq_budget", "AI usage / budget"),
    ("cogs_commands", "Cogy & app-commandy"),
]

FUNCTEST_LABELS: dict[str, str] = dict(FUNCTEST_CHECKS)


@dataclass
class CheckResult:
    """One functional check outcome.

    ``ok`` is True/False for pass/fail, or None for a *safe skip* (e.g. a
    component is not configured / over budget) which never counts as a failure.
    """

    key: str
    ok: bool | None
    detail: str = ""


@dataclass
class FunctestRun:
    """Mutable accumulator for a single /diag functest run.

    ``cleanup`` records human-readable descriptions of every piece of test data
    created so the report can show the teardown actually happened, and so a test
    can assert the battery leaves nothing behind.
    """

    results: list[CheckResult] = field(default_factory=list)
    cleanup: list[str] = field(default_factory=list)

    def add(self, key: str, ok: bool | None, detail: str = "") -> None:
        self.results.append(CheckResult(key, ok, detail))

    def track_cleanup(self, what: str) -> None:
        self.cleanup.append(what)


def summarize_functest(results: list[CheckResult]) -> dict[str, int]:
    """Count passed / failed / skipped over a list of CheckResult.

    ``passed`` counts ok is True, ``failed`` counts ok is False, ``skipped``
    counts ok is None. ``total`` excludes skips (a skip is neither a pass nor a
    fail), so "passed/total" reflects only the checks that actually ran.
    """
    passed = sum(1 for r in results if r.ok is True)
    failed = sum(1 for r in results if r.ok is False)
    skipped = sum(1 for r in results if r.ok is None)
    return {
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "total": passed + failed,
        "all_ok": failed == 0,
    }


def build_functest_report(
    results: list[CheckResult], cleanup: list[str] | None = None
) -> tuple[str, dict[str, int]]:
    """Compose the functest body text + summary from CheckResult records.

    Known checks are emitted first in FUNCTEST_CHECKS order, then any extras.
    Returns (report_text, summary) where summary is :func:`summarize_functest`.
    """
    by_key = {r.key: r for r in results}
    ordered_keys = [k for k, _ in FUNCTEST_CHECKS if k in by_key]
    ordered_keys += [r.key for r in results if r.key not in FUNCTEST_LABELS]
    lines: list[str] = []
    for key in ordered_keys:
        r = by_key.get(key)
        if r is None:
            continue
        label = FUNCTEST_LABELS.get(key, key)
        line = f"{status_icon(r.ok)} **{label}**"
        if r.detail:
            line += f" — {r.detail}"
        lines.append(line)

    summary = summarize_functest(results)
    failed_keys = [FUNCTEST_LABELS.get(r.key, r.key) for r in results if r.ok is False]
    footer_parts = [f"**{summary['passed']}/{summary['total']} prošlo**"]
    if summary["skipped"]:
        footer_parts.append(f"{summary['skipped']} přeskočeno")
    if failed_keys:
        footer_parts.append("selhalo: " + ", ".join(failed_keys))
    lines.append("")
    lines.append(" • ".join(footer_parts))
    if cleanup:
        lines.append(f"🧹 Úklid: {len(cleanup)} testovacích záznamů smazáno")
    return "\n".join(lines), summary


# --------------------------------------------------------------------------- #
# Cog
# --------------------------------------------------------------------------- #


class DiagnosticsCog(commands.Cog):
    """Test and self-check commands (testers / admins only)."""

    # CLASS-LEVEL /diag slash command group (staff/tester).
    # guild_only + Manage Server as the primary gate; the internal _is_authorized
    # (tester_ids / admin / moderator) is a second safeguard.
    diag = app_commands.Group(
        name="diag",
        description="Diagnostics (staff/tester)",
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

    # Note: slash commands live in the class-level `diag` group and register
    # automatically with the cog; the central guild-only sync is in main. No
    # tree.add_command/sync is needed here.

    # ----------------------------------------------------------- authorization #
    def _is_authorized(self, user: discord.abc.User | discord.Member) -> bool:
        """Tester ID, admin role, moderator role or Manage Server."""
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
        """Run the smoke test and return (report_text, vse_ok)."""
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
        except Exception as e:
            results["database"] = (False, f"chyba: {e}")

        # 2) AI service
        try:
            from bot.utils.ai_helper import get_ai_service

            svc = get_ai_service()
            if svc is None:
                results["ai_service"] = (None, "služba neinicializována")
            else:
                has_key = bool(
                    getattr(svc, "groq_api_key", "") or getattr(svc, "anthropic_api_key", "")
                )
                model = getattr(svc, "last_model", None) or "zatím nevoláno"
                provider = getattr(svc, "active_provider", "local")
                results["ai_service"] = (
                    has_key,
                    f"{provider}, model `{model}`" + ("" if has_key else " (chybí API klíč)"),
                )
        except Exception as e:
            results["ai_service"] = (False, f"chyba: {e}")

        # 3) Moderation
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
        except Exception as e:
            results["moderation"] = (False, f"chyba: {e}")

        # 4) Webserver /health
        web_ok, web_detail = await self._check_webserver_health()
        results["webserver"] = (web_ok, web_detail)

        # 5) Cog count
        try:
            n = len(self.bot.cogs)
            results["cogs"] = (n > 0, f"{n} načteno")
        except Exception as e:
            results["cogs"] = (False, f"chyba: {e}")

        # 6) Slash command count (guild)
        try:
            gobj = discord.Object(id=self.bot.config.guild_id)
            cmds = self.bot.tree.get_commands(guild=gobj)
            n = len(cmds)
            results["slash_commands"] = (True, f"{n} registrováno (guild)")
        except Exception as e:
            results["slash_commands"] = (None, f"nelze zjistit: {e}")

        # 7) Are the key cogs (Health, Diagnostics, Admin, AI) loaded?
        try:
            loaded = list(self.bot.cogs.keys())
            results["key_cogs"] = evaluate_required_cogs(loaded)
        except Exception as e:
            results["key_cogs"] = (None, f"nelze zjistit: {e}")

        return build_selftest_report(results)

    async def _check_webserver_health(self) -> tuple[bool | None, str]:
        """Check that the webserver /health endpoint is reachable (locally)."""
        web = getattr(self.bot, "web_server", None)
        if web is None:
            return (None, "web_server není na botu")
        host = getattr(web, "host", "0.0.0.0") or "0.0.0.0"
        port = getattr(web, "port", 80)
        # 0.0.0.0 cannot be called as a client — use loopback.
        connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
        url = f"http://{connect_host}:{port}/health"
        try:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=4)
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.get(url) as resp,
            ):
                ok = resp.status == 200
                return (ok, f"GET {url} → HTTP {resp.status}")
        except Exception as e:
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

    @diag.command(name="selftest", description="Smoke test of the bot components")
    async def selftest_slash(self, itx: Interaction) -> None:
        if not self._is_authorized(itx.user):
            return await self._deny_itx(itx)
        await itx.response.defer(ephemeral=True, thinking=True)
        report, all_ok = await self._run_selftest()
        await itx.followup.send(embed=self._selftest_embed(report, all_ok), ephemeral=True)

    # =============================================================== FUNCTEST #
    def _pool(self) -> Any | None:
        """Return the live asyncpg pool (or None) without raising."""
        try:
            from bot.database.database_service import database_service

            return getattr(database_service, "pool", None)
        except Exception:
            return None

    async def _run_functest(self) -> tuple[str, dict[str, int], list[str]]:
        """Run the deep functional battery.

        Every check is isolated in its own try/except so one failure never aborts
        the run, exercises REAL services/queries where possible, and cleans up any
        data it created. Returns (report_text, summary, cleanup_log).
        """
        run = FunctestRun()
        pool = self._pool()

        await self._check_db_roundtrip(run, pool)
        await self._check_moderation(run)
        await self._check_ai_chat(run)
        await self._check_economy_transfer(run, pool)
        await self._check_crud(run, pool)
        await self._check_self_role_panel(run, pool)
        await self._check_temprole(run, pool)

        # Webserver /health (reuse selftest helper).
        try:
            web_ok, web_detail = await self._check_webserver_health()
            run.add("webserver", web_ok, web_detail)
        except Exception as e:
            run.add("webserver", False, f"chyba: {e}")

        await self._check_groq_budget(run)
        self._check_cogs_commands(run)

        report, summary = build_functest_report(run.results, run.cleanup)
        return report, summary, run.cleanup

    # ---- 1) DB roundtrip: write + read XP for a fictional tester user --------- #
    async def _check_db_roundtrip(self, run: FunctestRun, pool: Any | None) -> None:
        if pool is None:
            run.add("db_roundtrip", None, "DB pool není dostupný (skip)")
            return
        try:
            from bot.database.queries.economy_queries import EconomyQueries, xp_to_level

            await EconomyQueries.ensure_schema(pool)
            # Write a known amount of xp/points, then read it back.
            await EconomyQueries.add_message_xp(pool, FUNCTEST_USER_A, xp=250, points=5)
            run.track_cleanup(f"xp_stats user {FUNCTEST_USER_A}")
            stats = await EconomyQueries.get_stats(pool, FUNCTEST_USER_A)
            xp = int((stats or {}).get("xp", 0))
            lvl = int((stats or {}).get("level", 0))
            expected_lvl = xp_to_level(xp)
            ok = stats is not None and xp >= 250 and lvl == expected_lvl
            run.add(
                "db_roundtrip",
                ok,
                f"xp={xp}, level={lvl} (očekáváno {expected_lvl})",
            )
        except Exception as e:
            run.add("db_roundtrip", False, f"chyba: {e}")
        finally:
            await self._cleanup_economy_user(pool, FUNCTEST_USER_A)

    # ---- 2) Moderation classification (PII safety + slur flag) ---------------- #
    async def _check_moderation(self, run: FunctestRun) -> None:
        mod = getattr(self.bot, "moderation_service", None)
        if mod is None or not hasattr(mod, "analyze_text"):
            run.add("moderation", None, "moderation_service nedostupný (skip)")
            return
        try:
            from bot.services.smart_moderation_service import detect_pii

            # Regression safety: none of these benign tokens may be flagged as PII.
            safe_inputs = {
                "@everyone": "@everyone hej lidi",
                "IP 192.168.1.1": "server běží na 192.168.1.1 dnes",
                "index 123456789": "moje číslo indexu je 123456789",
            }
            pii_hits = {name: detect_pii(text) for name, text in safe_inputs.items()}
            pii_safe = not any(pii_hits.values())

            # A normalized hate slur must register on the rule analyzer. We use a
            # leetspeak-obfuscated token so the literal slur never appears in
            # source; analyze_text folds it via the hard-term scan.
            hard_terms = (
                (getattr(mod, "config", {}) or {}).get("hard_terms", {}).get("hate_slurs", [])
            )
            slur_checked = bool(hard_terms)
            slur_flagged = True
            if slur_checked:
                sample = str(hard_terms[0])
                score, violations = mod.analyze_text(sample)
                # analyze_text only scans regex categories; the hard-term path is in
                # _matches_any_bad_word, so accept either signal as "flagged".
                slur_flagged = score > 0 or bool(violations) or mod._matches_any_bad_word(sample)

            ok = pii_safe and (slur_flagged if slur_checked else True)
            bad = [n for n, hit in pii_hits.items() if hit]
            detail_parts = []
            detail_parts.append(
                "PII bezpečné" if pii_safe else f"PII FALSE-POSITIVE: {', '.join(bad)}"
            )
            if slur_checked:
                detail_parts.append("slur flagged" if slur_flagged else "slur NEzachycen")
            else:
                detail_parts.append("hard_terms prázdné (slur skip)")
            run.add("moderation", ok, "; ".join(detail_parts))
        except Exception as e:
            run.add("moderation", False, f"chyba: {e}")

    # ---- 3) AI chat (respect budget; safe skip if over) ----------------------- #
    async def _check_ai_chat(self, run: FunctestRun) -> None:
        try:
            from bot.utils.ai_helper import get_ai_service

            svc = get_ai_service()
            if svc is None:
                run.add("ai_chat", None, "AI služba neinicializována (skip)")
                return
            if not (getattr(svc, "groq_api_key", "") or getattr(svc, "anthropic_api_key", "")):
                run.add("ai_chat", None, "chybí AI API klíč (skip)")
                return
            usage_svc = (
                getattr(svc, "budget_service", None)
                or getattr(svc, "usage_service", None)
                or getattr(self.bot, "groq_usage_service", None)
            )
            if usage_svc is not None:
                try:
                    if await usage_svc.is_over_budget():
                        run.add("ai_chat", None, "měsíční rozpočet vyčerpán (skip)")
                        return
                except Exception:
                    pass

            result = await svc.generate_response(
                messages=[{"role": "user", "content": "Odpověz jedním slovem: ahoj"}],
                max_tokens=16,
                temperature=0.0,
                purpose="diag_functest",
            )
            content = result.get("content", "") if isinstance(result, dict) else str(result)
            usage = result.get("usage", {}) if isinstance(result, dict) else {}
            tokens = int(usage.get("total_tokens", 0) or 0)
            ok = bool(content.strip())
            run.add(
                "ai_chat",
                ok,
                f"odpověď {len(content.strip())} zn., {tokens} tokenů",
            )
        except Exception as e:
            # BudgetExceededError and friends -> safe skip, not a hard failure.
            if "rozpočet" in str(e).lower() or "budget" in str(e).lower():
                run.add("ai_chat", None, f"rozpočet/budget (skip): {e}")
            else:
                run.add("ai_chat", False, f"chyba: {e}")

    # ---- 4) Economy transfer atomicity + cleanup ------------------------------ #
    async def _check_economy_transfer(self, run: FunctestRun, pool: Any | None) -> None:
        if pool is None:
            run.add("economy_transfer", None, "DB pool není dostupný (skip)")
            return
        try:
            from bot.database.queries.economy_queries import EconomyQueries

            await EconomyQueries.ensure_schema(pool)
            # Fund A, then move points A -> B atomically.
            await EconomyQueries.adjust_points(pool, FUNCTEST_USER_A, 100, meta="functest_seed")
            run.track_cleanup(f"xp_stats user {FUNCTEST_USER_A}")
            run.track_cleanup(f"xp_stats user {FUNCTEST_USER_B}")
            out = await EconomyQueries.transfer_points(
                pool, FUNCTEST_USER_A, FUNCTEST_USER_B, 40, meta="functest"
            )
            a_after = await EconomyQueries.get_stats(pool, FUNCTEST_USER_A)
            b_after = await EconomyQueries.get_stats(pool, FUNCTEST_USER_B)
            a_pts = int((a_after or {}).get("points", -1))
            b_pts = int((b_after or {}).get("points", -1))

            # Overspend must be refused and must NOT move any points (atomicity).
            overspend_refused = False
            try:
                await EconomyQueries.transfer_points(
                    pool, FUNCTEST_USER_A, FUNCTEST_USER_B, 10_000, meta="functest_overspend"
                )
            except ValueError:
                overspend_refused = True
            a_final = int(
                (await EconomyQueries.get_stats(pool, FUNCTEST_USER_A) or {}).get("points", -1)
            )

            ok = (
                out == {"from": 60, "to": 40}
                and a_pts == 60
                and b_pts == 40
                and a_pts >= 0
                and b_pts >= 0
                and overspend_refused
                and a_final == 60  # overspend left balance untouched
            )
            run.add(
                "economy_transfer",
                ok,
                f"A={a_pts}, B={b_pts}, overspend {'odmítnut' if overspend_refused else 'PROŠEL'}",
            )
        except Exception as e:
            run.add("economy_transfer", False, f"chyba: {e}")
        finally:
            await self._cleanup_economy_user(pool, FUNCTEST_USER_A)
            await self._cleanup_economy_user(pool, FUNCTEST_USER_B)

    # ---- 5) CRUD: poll + tag create/read/delete ------------------------------- #
    async def _check_crud(self, run: FunctestRun, pool: Any | None) -> None:
        if pool is None:
            run.add("crud", None, "DB pool není dostupný (skip)")
            return
        guild_id = int(getattr(self.bot.config, "guild_id", 0) or 0)
        test_msg_id = -FUNCTEST_USER_A  # negative -> never a real message id
        tag_name = "__functest_tag__"
        ok_parts: list[str] = []
        crud_ok = True
        try:
            from bot.database.queries.utility_queries import PollVoteQueries, TagQueries

            # ---- poll ----
            await PollVoteQueries.ensure_schema(pool)
            await PollVoteQueries.create_poll(
                pool,
                message_id=test_msg_id,
                channel_id=-1,
                guild_id=guild_id,
                author_id=FUNCTEST_USER_A,
                question="functest?",
                options=["a", "b"],
            )
            run.track_cleanup(f"util_polls message {test_msg_id}")
            got = await PollVoteQueries.get_poll(pool, test_msg_id)
            poll_ok = got is not None and got.get("options") == ["a", "b"]
            await PollVoteQueries.close_poll(pool, test_msg_id)
            ok_parts.append("poll ✓" if poll_ok else "poll ✗")
            crud_ok = crud_ok and poll_ok

            # ---- tag ----
            await TagQueries.ensure_schema(pool)
            await TagQueries.set_tag(
                pool,
                guild_id=guild_id,
                name=tag_name,
                content="functest-content",
                author_id=FUNCTEST_USER_A,
            )
            run.track_cleanup(f"tag {tag_name}")
            tag = await TagQueries.get_tag(pool, guild_id, tag_name)
            deleted = await TagQueries.delete_tag(pool, guild_id, tag_name)
            tag_ok = (
                tag is not None and tag.get("content") == "functest-content" and deleted is True
            )
            ok_parts.append("tag ✓" if tag_ok else "tag ✗")
            crud_ok = crud_ok and tag_ok
            run.add("crud", crud_ok, ", ".join(ok_parts))
        except Exception as e:
            run.add("crud", False, f"chyba: {e}")
        finally:
            # Cleanup poll rows + (best effort) tag if delete above didn't run.
            try:
                async with pool.acquire() as conn:
                    await conn.execute("DELETE FROM poll_votes WHERE message_id=$1", test_msg_id)
                    await conn.execute("DELETE FROM util_polls WHERE message_id=$1", test_msg_id)
                    await conn.execute(
                        "DELETE FROM tags WHERE guild_id=$1 AND name=$2", guild_id, tag_name
                    )
            except Exception:
                pass

    # ---- 6) Reaction/self-role panel create/read/delete ----------------------- #
    async def _check_self_role_panel(self, run: FunctestRun, pool: Any | None) -> None:
        if pool is None:
            run.add("self_role_panel", None, "DB pool není dostupný (skip)")
            return
        guild_id = int(getattr(self.bot.config, "guild_id", 0) or 0)
        test_msg_id = -(FUNCTEST_USER_A + 100)
        try:
            from bot.database.queries.reaction_roles_queries import ReactionRolesQueries

            await ReactionRolesQueries.ensure_schema(pool)
            await ReactionRolesQueries.create_panel(
                pool,
                message_id=test_msg_id,
                guild_id=guild_id,
                channel_id=-1,
                title="functest panel",
                roles={"123": "Test Role"},
            )
            run.track_cleanup(f"reaction_role_panels message {test_msg_id}")
            panel = await ReactionRolesQueries.get_panel(pool, test_msg_id)
            read_ok = panel is not None and panel.get("roles") == {"123": "Test Role"}
            deleted = await ReactionRolesQueries.delete_panel(pool, test_msg_id)
            ok = read_ok and deleted is True
            run.add(
                "self_role_panel",
                ok,
                f"načten={read_ok}, smazán={deleted}",
            )
        except Exception as e:
            run.add("self_role_panel", False, f"chyba: {e}")
        finally:
            try:
                async with pool.acquire() as conn:
                    await conn.execute(
                        "DELETE FROM reaction_role_panels WHERE message_id=$1", test_msg_id
                    )
            except Exception:
                pass

    # ---- 7) Temprole expiry / reaper logic ------------------------------------ #
    async def _check_temprole(self, run: FunctestRun, pool: Any | None) -> None:
        if pool is None:
            run.add("temprole", None, "DB pool není dostupný (skip)")
            return
        guild_id = int(getattr(self.bot.config, "guild_id", 0) or 0)
        row_id: int | None = None
        try:
            from bot.database.queries.onboarding_extras_queries import OnboardingExtrasQueries

            await OnboardingExtrasQueries.ensure_schema(pool)
            # Expiry in the past -> reaper must treat it as expired.
            past = datetime.now(UTC) - timedelta(minutes=5)
            row_id = await OnboardingExtrasQueries.add_temp_role(
                pool,
                guild_id=guild_id,
                user_id=FUNCTEST_USER_A,
                role_id=123,
                expires_at=past,
            )
            if row_id is not None:
                run.track_cleanup(f"temp_roles id {row_id}")
            now = datetime.now(UTC)
            expired = await OnboardingExtrasQueries.get_expired(pool, now)
            picked = any(int(r.get("id", 0)) == int(row_id or 0) for r in expired)
            run.add(
                "temprole",
                picked,
                f"reaper označil expiraci v minulosti: {'ano' if picked else 'NE'}",
            )
        except Exception as e:
            run.add("temprole", False, f"chyba: {e}")
        finally:
            try:
                if row_id is not None:
                    from bot.database.queries.onboarding_extras_queries import (
                        OnboardingExtrasQueries,
                    )

                    await OnboardingExtrasQueries.delete_temp_role(pool, row_id)
            except Exception:
                pass

    # ---- 9) Groq usage / budget read ------------------------------------------ #
    async def _check_groq_budget(self, run: FunctestRun) -> None:
        usage_svc = getattr(self.bot, "ai_budget_service", None) or getattr(
            self.bot, "groq_usage_service", None
        )
        if usage_svc is None:
            run.add("groq_budget", None, "groq_usage_service nedostupný (skip)")
            return
        try:
            spend = await usage_svc.month_spend_usd()
            budget = float(getattr(usage_svc, "monthly_budget_usd", 0.0) or 0.0)
            ok = spend >= 0 and (budget <= 0 or spend <= budget)
            run.add(
                "groq_budget",
                ok,
                f"spend ${spend:.4f} / budget ${budget:.2f}",
            )
        except Exception as e:
            run.add("groq_budget", False, f"chyba: {e}")

    # ---- 10) Cogs + app-commands inventory ------------------------------------ #
    def _check_cogs_commands(self, run: FunctestRun) -> None:
        try:
            n_cogs = len(self.bot.cogs)
            gobj = discord.Object(id=int(getattr(self.bot.config, "guild_id", 0) or 0))
            cmds = self.bot.tree.get_commands(guild=gobj)
            cmd_names = {c.name for c in cmds}
            wanted = {"mod", "ai", "auth", "verify", "diag"}
            present = wanted & cmd_names
            missing = wanted - cmd_names
            ok = n_cogs > 0 and not missing
            detail = (
                f"{n_cogs} cogů, {len(cmds)} app-commandů, skupiny: {len(present)}/{len(wanted)}"
            )
            if missing:
                detail += f" (chybí: /{', /'.join(sorted(missing))})"
            run.add("cogs_commands", ok, detail)
        except Exception as e:
            run.add("cogs_commands", False, f"chyba: {e}")

    async def _cleanup_economy_user(self, pool: Any | None, user_id: int) -> None:
        """Remove all functest economy rows for a fictional tester id (never raises)."""
        if pool is None:
            return
        try:
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM xp_events WHERE user_id=$1", user_id)
                await conn.execute("DELETE FROM xp_stats WHERE user_id=$1", user_id)
        except Exception:
            pass

    def _functest_embed(self, report: str, summary: dict[str, int]) -> discord.Embed:
        all_ok = summary.get("all_ok", False)
        level = LogLevel.SUCCESS if all_ok else LogLevel.WARNING
        color, emoji = level.value
        title = (
            f"{emoji} Functest {'OK' if all_ok else 'se zjištěními'} "
            f"({summary.get('passed', 0)}/{summary.get('total', 0)})"
        )
        embed = discord.Embed(title=title, description=report or "—", color=color)
        embed.set_footer(text="Diagnostics • functest (bezpečné, uklízí po sobě)")
        return embed

    @commands.command(name="functest")
    async def functest_prefix(self, ctx: commands.Context) -> None:
        if not self._is_authorized(ctx.author):
            return await self._deny_ctx(ctx)
        report, summary, _ = await self._run_functest()
        await ctx.send(embed=self._functest_embed(report, summary))

    @diag.command(
        name="functest",
        description="Deep, safe functional test of the bot (cleans up after itself)",
    )
    async def functest_slash(self, itx: Interaction) -> None:
        if not self._is_authorized(itx.user):
            return await self._deny_itx(itx)
        await itx.response.defer(ephemeral=True, thinking=True)
        report, summary, _ = await self._run_functest()
        await itx.followup.send(embed=self._functest_embed(report, summary), ephemeral=True)

    # =============================================================== MODTEST #
    async def _run_modtest(self, text: str) -> discord.Embed:
        """Run text through moderation (rule + AI) and return a preview embed."""
        # Rule-based
        suspicion = 0
        violations: list[str] = []
        try:
            mod = getattr(self.bot, "moderation_service", None)
            if mod is not None and hasattr(mod, "analyze_text"):
                suspicion, violations = mod.analyze_text(text)
        except Exception as e:
            logger.debug(f"[Diagnostics] rule analyze failed: {e}")

        # AI moderation (optional)
        ai_result: dict[str, Any] | None = None
        try:
            from bot.utils.ai_helper import get_ai_service, moderate_message

            if get_ai_service() is not None:
                ai_result = await moderate_message(text)
        except Exception as e:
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

    @diag.command(name="modtest", description="Preview moderation classification without acting")
    @app_commands.describe(text="Text to test")
    async def modtest_slash(self, itx: Interaction, text: str) -> None:
        if not self._is_authorized(itx.user):
            return await self._deny_itx(itx)
        await itx.response.defer(ephemeral=True, thinking=True)
        await itx.followup.send(embed=await self._run_modtest(text), ephemeral=True)

    # =============================================================== AUTHTEST #
    async def _run_authtest(self, user_id: int) -> discord.Embed:
        """Generate a test CAS login URL and check webserver /health."""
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
            except Exception as e:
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

    @diag.command(name="authtest", description="Generate a test CAS login URL and check /health")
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
                purpose="diagnostics",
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
            embed.add_field(name="Provider", value=result.get("provider", "unknown"), inline=True)
            if model:
                embed.add_field(name="Model", value=f"`{model}`", inline=True)

            # Monthly spend (if there is a usage service).
            usage_svc = getattr(self.bot, "ai_budget_service", None) or getattr(
                self.bot, "groq_usage_service", None
            )
            if usage_svc is not None:
                try:
                    spend = await usage_svc.month_spend_usd()
                    embed.add_field(name="Měsíční spend", value=f"${spend:.4f}", inline=True)
                except Exception:
                    pass
            embed.set_footer(text="Diagnostics • aitest")
            return embed
        except Exception as e:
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

    @diag.command(
        name="aitest", description="Send a prompt to the AI chat and return reply + tokens"
    )
    @app_commands.rename(dotaz="query")
    @app_commands.describe(dotaz="Prompt for the AI")
    async def aitest_slash(self, itx: Interaction, dotaz: str) -> None:
        if not self._is_authorized(itx.user):
            return await self._deny_itx(itx)
        await itx.response.defer(ephemeral=True, thinking=True)
        await itx.followup.send(embed=await self._run_aitest(dotaz), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DiagnosticsCog(bot))
