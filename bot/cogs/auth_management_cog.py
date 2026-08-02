"""
bot/cogs/auth_management_cog.py
Roční re-verifikační kampaň a vynucování ověření.

Přepsáno 2026-08-02 po vyhodnocení srpnové kampaně. Tři věci se ukázaly jako
špatně a všechny tři jsou tu opravené:

1. **Rozsah.** Purge odebíral *všechny* role kromě chráněných, přestože ověření
   uděluje jen Student/Teacher (`auth_service.assign_discord_role`). Lidé tak
   přišli i o role, které si sami nastavili — fakulta, ročník, herní role, 18+.
   Nově platí symetrie: **re-verifikace odebere přesně to, co ověření uděluje**
   (viz `sso_managed_role_ids`).

2. **Perzistence.** Zálohy rolí a stav fronty žily v JSON souborech uvnitř
   kontejneru, který nemá mountnutý `/app/data`. Jeden update přes Watchtower =
   2 939 lidí bez rolí a bez možnosti je vrátit. Stav je nově v databázi
   (`ReverificationQueries`), JSON se při startu jednorázově naimportuje.

3. **Doručování.** Když selhalo DM, bot pingnul člověka v kanálu a **zprávu po
   pěti sekundách smazal** — 1 123 lidí tak fakticky nedostalo nic. Nově se
   nedoručitelní evidují a dostanou jedno trvalé, dávkové oznámení.
"""

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.database.queries.reverification_queries import (
    ReverificationQueries,
    current_campaign,
)
from bot.services.logging_service import LogLevel

logger = logging.getLogger(__name__)

# Kolik lidí zpracovat v jedné dávce a jak často dávky jezdí.
BATCH_SIZE = 100
BATCH_INTERVAL_MINUTES = 5
# Rozestup mezi jednotlivými DM. Discord otevření DM kanálu limituje tvrdě;
# 0.5 s z puvodni verze vyrobilo 112x HTTP 429 a část výzev se ztratila.
DM_DELAY_S = 1.2
# Kolik zmínek se vejde do jedné veřejné připomínky.
MENTIONS_PER_MESSAGE = 40


def _clean_role_id_set(*role_ids) -> set[int]:
    """Sestaví množinu platných ID rolí, zahodí ``None`` a ``0``.

    ``0`` je sentinel pro nenastavenou volitelnou roli (moderator/vip mají
    v configu default ``"0"``). Žádná reálná role nemá id 0, takže by v
    množině byla přinejlepším mrtvá váha a přinejhorším by maskovala chybu.
    """
    out: set[int] = set()
    for rid in role_ids:
        if rid is None:
            continue
        try:
            rid_int = int(rid)
        except (TypeError, ValueError):
            continue
        if rid_int > 0:
            out.add(rid_int)
    return out


def sso_managed_role_ids(config) -> set[int]:
    """Role, které uděluje ověření — a jen ty tedy re-verifikace odebírá.

    ``auth_service.assign_discord_role`` přiřazuje výhradně ``student_role_id``
    nebo ``teacher_role_id``. Fakulty (FEI, EKF…), ročníky (1B, 2B…), studijní
    forma i Erasmus jsou **self-role** z ``/selfrole_classes`` — ověření je
    nikdy neudělilo, takže je nemá co brát.

    ``REVERIFY_EXTRA_ROLE_IDS`` je únikový východ pro případ, že by se okruh
    rolí navázaných na ověření někdy rozšířil, bez nutnosti měnit kód.
    """
    ids = _clean_role_id_set(
        getattr(config, "student_role_id", None),
        getattr(config, "teacher_role_id", None),
    )
    extra = os.getenv("REVERIFY_EXTRA_ROLE_IDS", "")
    if extra.strip():
        ids |= _clean_role_id_set(*[p.strip() for p in extra.split(",") if p.strip()])
    return ids


def user_is_active(row) -> bool:
    """Čistý helper: je řádek z ``users`` aktivní (ověřený) účet?

    Snese ``None`` (uživatel není v DB) i mapping-like řádky. Používá to
    ``claim_role`` a spol., aby šla brána testovat bez databáze.
    """
    if not row:
        return False
    try:
        return row["activity"] == 1
    except (KeyError, TypeError):
        return False


def estimate_purge_minutes(
    queue_len: int, batch_size: int = BATCH_SIZE, interval_minutes: int = BATCH_INTERVAL_MINUTES
) -> float:
    """Čistý helper: odhad zbývajícího času purge v minutách."""
    if queue_len <= 0 or batch_size <= 0:
        return 0.0
    import math

    batches = math.ceil(queue_len / batch_size)
    return round(batches * interval_minutes, 1)


def should_start_campaign(now: datetime, state: dict | None, campaign: str) -> bool:
    """Má se dnes rozjet roční kampaň?

    Čistá funkce, protože právě tady byla tichá chyba: původní kód se ptal jen
    na ``not purge_in_progress``. Když bot 1. srpna spadl a nastartoval po
    dokončení purge, ``daily_check`` se spustil hned po startu a **rozjel celou
    kampaň znovu** — tentokrát proti lidem, kteří se to ráno zrovna ověřili.

    Kampaň se proto pouští jen když pro daný ``campaign`` (YYYY-MM) ještě
    neběžela ani neproběhla.
    """
    if now.month != 8 or now.day != 1:
        return False
    if not state:
        return True
    if state.get("in_progress"):
        return False
    return state.get("campaign") != campaign


class AuthManagementCog(commands.Cog):
    """Spravuje roční re-verifikaci a vynucování ověření."""

    # Staff skupina příkazů. Na úrovni třídy, aby ji discord.py zaregistroval
    # při přidání cogu; centrální guild-only sync je v main._sync_app_commands.
    auth = app_commands.Group(
        name="auth",
        description="Správa ověření (staff)",
        guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )

    def __init__(self, bot, db_pool, config, embed_logger):
        self.bot = bot
        self.db_pool = db_pool
        self.config = config
        self.embed_logger = embed_logger

        # Poslední kopie dat z éry JSON souborů. Jednorázově se naimportuje do
        # databáze a pak se na ni už nesahá (nemaže se — je to záložní kopie).
        self.legacy_backup_file = Path("data/role_backups.json")

        self.purge_in_progress = False
        self.purge_queue: list[int] = []
        self.campaign: str = current_campaign()
        self.protected_roles: set[int] = set()
        self._schema_ready = False

        self.load_config()

        self.daily_check.start()
        self.purge_processor.start()

    def cog_unload(self):
        self.daily_check.cancel()
        self.purge_processor.cancel()

    def load_config(self):
        """Načte chráněné role z configu (bez None a bez sentinelu 0)."""
        self.protected_roles = _clean_role_id_set(
            self.config.admin_role_id,
            getattr(self.config, "moderator_role_id", None),
            getattr(self.config, "host_role_id", None),
            getattr(self.config, "absolvent_role_id", None),
            getattr(self.config, "vip_role_id", None),
        )

    # ------------------------------------------------------------------ #
    # Stav (databáze)
    # ------------------------------------------------------------------ #

    async def ensure_ready(self) -> None:
        """Založí schéma, naimportuje legacy JSON a načte stav fronty.

        Volá se líně z obou smyček, aby konstruktor cogu nemusel být async a
        aby výpadek databáze při startu neshodil celý bot.
        """
        if self._schema_ready or self.db_pool is None:
            return
        try:
            await ReverificationQueries.ensure_schema(self.db_pool)
        except Exception as e:
            logger.error(f"ensure_ready: schéma se nepodařilo založit: {e}")
            return

        # Jednorázový import ze souboru, který přežil jen shodou okolností.
        try:
            if self.legacy_backup_file.exists():
                already = await ReverificationQueries.pending_count(self.db_pool)
                if already == 0:
                    n = await ReverificationQueries.import_legacy_json(
                        self.db_pool, self.legacy_backup_file, campaign="2026-08"
                    )
                    if n:
                        logger.warning(
                            f"Naimportováno {n} záloh rolí ze souboru "
                            f"{self.legacy_backup_file} do databáze"
                        )
                        await self._log_admin(
                            "Zálohy rolí přeneseny do databáze",
                            f"Ze souboru `{self.legacy_backup_file}` naimportováno "
                            f"**{n}** záloh. Stav kampaně už nezávisí na "
                            "efemérním filesystemu kontejneru.",
                            LogLevel.SUCCESS,
                        )
        except Exception as e:
            logger.error(f"ensure_ready: import legacy záloh selhal: {e}")

        try:
            state = await ReverificationQueries.load_state(self.db_pool)
            if state:
                self.purge_in_progress = bool(state.get("in_progress"))
                self.purge_queue = [int(u) for u in (state.get("queue") or [])]
                self.campaign = state.get("campaign") or self.campaign
        except Exception as e:
            logger.error(f"ensure_ready: stav kampaně se nepodařilo načíst: {e}")
            return

        self._schema_ready = True

    async def _persist_state(self, *, started: bool = False, finished: bool = False) -> None:
        try:
            await ReverificationQueries.save_state(
                self.db_pool,
                campaign=self.campaign,
                in_progress=self.purge_in_progress,
                queue=self.purge_queue,
                started=started,
                finished=finished,
            )
        except Exception as e:
            logger.error(f"Stav kampaně se nepodařilo uložit: {e}")

    async def _log_admin(
        self,
        title: str,
        description: str,
        level: LogLevel = LogLevel.INFO,
        fields: dict[str, str] | None = None,
    ) -> None:
        """Pošle stav kampaně do admin logu. Nikdy nevyhodí výjimku."""
        if not self.embed_logger:
            return
        try:
            await self.embed_logger.log_custom(
                service="Authentication",
                title=title,
                description=description,
                level=level,
                fields=fields or {},
            )
        except Exception as e:
            logger.warning(f"Admin log se nepodařilo odeslat ({title}): {e}")

    # ------------------------------------------------------------------ #
    # Role
    # ------------------------------------------------------------------ #

    async def restore_user_roles(
        self, member: discord.Member, *, via: str = "sso", exclude_sso: bool = False
    ) -> list[str]:
        """Vrátí zazálohované role. Vrací jména rolí, které opravdu přibyly.

        ``exclude_sso=True`` vynechá role udělované ověřením — to je cesta pro
        Host/Absolvent, kde člověk dostane zpět své vlastní role (herní, 18+,
        fakulta), ale **ne** studentskou identitu, kterou si nepotvrdil.

        Záloha se označí za vyřízenou v obou případech, takže druhé volání je
        no-op.
        """
        pending = await ReverificationQueries.get_pending(self.db_pool, member.id)
        if pending is None:
            return []

        guild = member.guild
        managed = sso_managed_role_ids(self.config)
        restored: list[str] = []
        to_add: list[discord.Role] = []

        for role_id in pending:
            if exclude_sso and role_id in managed:
                continue
            role = guild.get_role(role_id)
            if role and role not in member.roles:
                to_add.append(role)

        # Jedno volání API místo N — méně 429 a atomické z pohledu Discordu.
        if to_add:
            try:
                await member.add_roles(*to_add, reason="Obnova rolí po re-verifikaci")
                restored = [r.name for r in to_add]
            except discord.Forbidden:
                logger.error(f"Chybí oprávnění vrátit role uživateli {member.id}")
                await self._log_admin(
                    "Role se nepodařilo vrátit",
                    f"<@{member.id}> — bot nemá oprávnění (hierarchie rolí).",
                    LogLevel.ERROR,
                    {"Uživatel": f"<@{member.id}>", "Role": ", ".join(r.name for r in to_add)},
                )
                return []
            except Exception as e:
                logger.error(f"Vrácení rolí uživateli {member.id} selhalo: {e}")
                await self._log_admin(
                    "Role se nepodařilo vrátit",
                    f"<@{member.id}> — {e}",
                    LogLevel.ERROR,
                    {"Uživatel": f"<@{member.id}>"},
                )
                return []

        if restored:
            logger.info(f"Vráceny role uživateli {member.id}: {', '.join(restored)}")

        await ReverificationQueries.mark_restored(self.db_pool, member.id, via)
        return restored

    async def remove_verification(self, member: discord.Member, backup_roles: bool = True):
        """Odebere ověření — tedy role, které ověření udělilo, a nic víc."""
        managed = sso_managed_role_ids(self.config)
        roles_to_remove = [
            r
            for r in member.roles
            if r.id in managed
            and r.id not in self.protected_roles
            and r != member.guild.default_role
        ]

        if backup_roles and roles_to_remove:
            try:
                await ReverificationQueries.save_backup(
                    self.db_pool,
                    member.id,
                    [r.id for r in roles_to_remove],
                    campaign=self.campaign,
                )
            except Exception as e:
                # Bez zálohy role neodebíráme — jinak není co vracet.
                logger.error(f"Záloha rolí pro {member.id} selhala, ověření ponecháno: {e}")
                return

        if roles_to_remove:
            try:
                await member.remove_roles(*roles_to_remove, reason="Vyžádána roční re-verifikace")
            except discord.Forbidden:
                logger.error(f"Chybí oprávnění odebrat role uživateli {member.id}")
                await self._log_admin(
                    "Role se nepodařilo odebrat",
                    f"<@{member.id}> — bot nemá oprávnění (hierarchie rolí).",
                    LogLevel.WARNING,
                    {"Uživatel": f"<@{member.id}>"},
                )
                return
            except Exception as e:
                logger.error(f"Odebrání rolí uživateli {member.id} selhalo: {e}")
                return

        if self.db_pool is None:
            logger.warning(
                f"remove_verification: db_pool je None, DB update pro {member.id} přeskočen"
            )
            return
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute("UPDATE users SET activity = 0 WHERE id = $1", member.id)
        except Exception as e:
            logger.error(f"remove_verification: DB update pro {member.id} selhal: {e}")

    def is_protected(self, member: discord.Member) -> bool:
        return any(role.id in self.protected_roles for role in member.roles)

    def _admin_role_ids(self) -> set[int]:
        """Role, které dávají přístup ke správě (admin + moderátor), bez 0."""
        return _clean_role_id_set(
            self.config.admin_role_id,
            getattr(self.config, "moderator_role_id", None),
        )

    def is_admin(self, member: discord.Member) -> bool:
        """Drží člen admin/mod roli, nebo má rovnou admin oprávnění?

        Fallback na Discord oprávnění ``administrator`` znamená, že čerstvě
        nastavený server (nenastavená role moderátora, špatná ID) nezamkne
        skutečné adminy venku.
        """
        admin_ids = self._admin_role_ids()
        if any(r.id in admin_ids for r in getattr(member, "roles", [])):
            return True
        perms = getattr(member, "guild_permissions", None)
        return bool(perms and perms.administrator)

    # ------------------------------------------------------------------ #
    # Doručování výzev
    # ------------------------------------------------------------------ #

    def _reverify_embed(self, *, forced_by_staff: bool = False) -> discord.Embed:
        """Výzva k ověření, česky i anglicky."""
        if forced_by_staff:
            title = "🔐 Vyžadováno nové ověření / Re-verification required"
            intro = (
                "Administrátor tě požádal o nové ověření VŠB účtu.\n"
                "*An administrator has asked you to verify your VSB account again.*"
            )
        else:
            title = "🔐 Roční ověření VŠB účtu / Yearly VSB verification"
            intro = (
                "Platnost tvého ověření vypršela — jednou ročně si ověření "
                "obnovujeme, aby na serveru zůstali skuteční studenti a zaměstnanci.\n"
                "*Your verification has expired. We refresh it once a year so the "
                "server stays students and staff only.*"
            )

        embed = discord.Embed(
            title=title,
            description=intro,
            color=discord.Color.blurple(),
            timestamp=datetime.now(UTC),
        )
        embed.add_field(
            name="Co teď? / What now?",
            value=(
                f"Přihlas se přes VŠB SSO v kanálu "
                f"<#{self.config.verification_channel_id}>. Trvá to minutu.\n"
                f"*Verify via VSB SSO in <#{self.config.verification_channel_id}>. "
                "It takes a minute.*"
            ),
            inline=False,
        )
        embed.add_field(
            name="Co jsi ztratil / What you lost",
            value=(
                "Jen roli **Student**/**Teacher**. Fakulta, ročník, herní role "
                "i ostatní role ti zůstaly.\n"
                "*Only the **Student**/**Teacher** role. Your faculty, year, game "
                "and other roles are untouched.*"
            ),
            inline=False,
        )
        embed.add_field(
            name="Už nestuduješ? / No longer a student?",
            value=(
                "Ve verifikačním kanálu si vezmi roli **Absolvent** nebo **Host** "
                "a zůstaň s námi.\n"
                "*Grab the **Absolvent** or **Host** role in the verification "
                "channel and stay with us.*"
            ),
            inline=False,
        )
        embed.set_footer(text="VŠB Discord")
        return embed

    async def notify_user(
        self, user_id: int, embed: discord.Embed, *, campaign: str | None = None
    ) -> str:
        """Pošle výzvu do DM. Vrací ``dm`` nebo ``unreachable``.

        Oproti původní verzi tu **není** fallback, který pingne v kanálu a
        zprávu po pěti sekundách smaže. Takový ping viděl jen ten, kdo se zrovna
        koukal — 1 123 lidí tak fakticky nedostalo nic. Nedoručitelní se místo
        toho zapíšou a dostanou jedno trvalé dávkové oznámení
        (``announce_unreachable``).
        """
        campaign = campaign or self.campaign
        method = "unreachable"
        err: str | None = None

        try:
            user = self.bot.get_user(int(user_id)) or await self.bot.fetch_user(int(user_id))
            await user.send(embed=embed)
            method = "dm"
            logger.info(f"Výzva k re-verifikaci odeslána do DM uživateli {user_id}")
        except discord.Forbidden:
            err = "zavřené DM"
        except discord.HTTPException as e:
            err = f"HTTP {getattr(e, 'status', '?')}: {e}"
            # Při 429 si počkáme, ať nezhoršujeme situaci pro zbytek dávky.
            if getattr(e, "status", None) == 429:
                retry = float(getattr(e, "retry_after", 5.0) or 5.0)
                logger.warning(f"Rate limit při DM {user_id}, čekám {retry:.1f}s")
                await asyncio.sleep(min(retry, 60.0))
        except Exception as e:  # duvod chceme znat, ne spolknout
            err = str(e)

        if err:
            logger.info(f"DM uživateli {user_id} neprošlo ({err})")

        try:
            await ReverificationQueries.record_notice(
                self.db_pool, int(user_id), campaign=campaign, method=method, error=err
            )
        except Exception as e:
            logger.warning(f"Záznam o doručení pro {user_id} se nepodařilo uložit: {e}")

        return method

    async def announce_unreachable(self) -> int:
        """Jedno trvalé oznámení pro ty, komu neprošlo DM.

        Zmínky jdou po dávkách do verifikačního kanálu a **nemažou se**. Je to
        jediný způsob, jak se k člověku se zavřenými DM dostat, a zároveň
        nezahltit kanál tisícem samostatných zpráv.
        """
        if self.db_pool is None:
            return 0
        try:
            ids = await ReverificationQueries.unreachable(self.db_pool, self.campaign)
        except Exception as e:
            logger.error(f"Seznam nedoručených se nepodařilo načíst: {e}")
            return 0
        if not ids:
            return 0

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return 0
        channel = guild.get_channel(int(self.config.verification_channel_id))
        if channel is None:
            logger.error("announce_unreachable: verifikační kanál nenalezen")
            return 0

        # Jen ti, kdo na serveru pořád jsou.
        present = [uid for uid in ids if guild.get_member(uid) is not None]
        if not present:
            return 0

        try:
            await channel.send(embed=self._reverify_embed())
        except Exception as e:
            logger.error(f"announce_unreachable: úvodní embed se neodeslal: {e}")
            return 0

        sent = 0
        for i in range(0, len(present), MENTIONS_PER_MESSAGE):
            chunk = present[i : i + MENTIONS_PER_MESSAGE]
            try:
                await channel.send(
                    "Nešlo nám vás zastihnout v soukromé zprávě: "
                    + " ".join(f"<@{u}>" for u in chunk),
                    allowed_mentions=discord.AllowedMentions(users=True),
                )
                sent += len(chunk)
                await asyncio.sleep(2.0)
            except Exception as e:
                logger.error(f"announce_unreachable: dávka se neodeslala: {e}")
                break

        await self._log_admin(
            "Veřejná připomínka odeslána",
            f"Zmíněno **{sent}** lidí, kterým neprošla soukromá zpráva.",
            LogLevel.INFO,
            {"Kampaň": self.campaign, "Kanál": f"<#{self.config.verification_channel_id}>"},
        )
        return sent

    # ------------------------------------------------------------------ #
    # Smyčky
    # ------------------------------------------------------------------ #

    @tasks.loop(hours=24)
    async def daily_check(self):
        """Denní kontrola: srpnová kampaň a předstih upozornění."""
        if self.db_pool is None:
            return
        await self.ensure_ready()

        now = datetime.now(UTC)
        campaign = current_campaign(now)

        try:
            state = await ReverificationQueries.load_state(self.db_pool)
        except Exception as e:
            logger.error(f"daily_check: stav se nepodařilo načíst: {e}")
            return

        if should_start_campaign(now, state, campaign):
            self.campaign = campaign
            await self.start_yearly_purge()

        if now.month == 7 and now.day == 1:
            await self.send_reverification_warnings()

    @tasks.loop(minutes=BATCH_INTERVAL_MINUTES)
    async def purge_processor(self):
        """Zpracovává frontu po dávkách."""
        if self.db_pool is None:
            return
        await self.ensure_ready()

        if not self.purge_in_progress or not self.purge_queue:
            return

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return

        batch = self.purge_queue[:BATCH_SIZE]
        self.purge_queue = self.purge_queue[BATCH_SIZE:]
        remaining = len(self.purge_queue)

        embed = self._reverify_embed()
        stats = {"removed": 0, "dm": 0, "unreachable": 0, "skipped": 0, "failed": 0}

        for user_id in batch:
            try:
                member = guild.get_member(int(user_id))
                if not member or self.is_protected(member):
                    stats["skipped"] += 1
                    continue
                await self.remove_verification(member)
                stats["removed"] += 1
                method = await self.notify_user(int(user_id), embed)
                stats[method if method in stats else "unreachable"] += 1
                await asyncio.sleep(DM_DELAY_S)
            except Exception as e:
                stats["failed"] += 1
                logger.error(f"Chyba při zpracování {user_id}: {e}")

        await self._persist_state()

        # Průběh do admin logu — dřív tam nešlo nic mezi startem a koncem.
        await self._log_admin(
            "Re-verifikace: dávka zpracována",
            f"Zbývá **{remaining}** lidí (~{estimate_purge_minutes(remaining)} min).",
            LogLevel.INFO,
            {
                "Kampaň": self.campaign,
                "Odebráno": str(stats["removed"]),
                "DM doručeno": str(stats["dm"]),
                "Nedoručitelných": str(stats["unreachable"]),
                "Přeskočeno": str(stats["skipped"]),
                "Chyb": str(stats["failed"]),
                "Zbývá": str(remaining),
            },
        )

        if not self.purge_queue:
            self.purge_in_progress = False
            await self._persist_state(finished=True)
            logger.info("Roční re-verifikační kampaň dokončena")

            notices = await ReverificationQueries.notice_stats(self.db_pool, self.campaign)
            pending = await ReverificationQueries.pending_count(self.db_pool, self.campaign)
            await self._log_admin(
                "Re-verifikace dokončena",
                "Fronta je prázdná. Následuje veřejná připomínka pro ty, " "komu neprošlo DM.",
                LogLevel.SUCCESS,
                {
                    "Kampaň": self.campaign,
                    "DM doručeno": str(notices.get("dm", 0)),
                    "Nedoručitelných": str(notices.get("unreachable", 0)),
                    "Čeká na návrat": str(pending),
                },
            )
            await self.announce_unreachable()

    @daily_check.before_loop
    async def _before_daily_check(self):
        await self.bot.wait_until_ready()

    @purge_processor.before_loop
    async def _before_purge_processor(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------------ #
    # Kampaň
    # ------------------------------------------------------------------ #

    async def start_yearly_purge(self):
        """Sestaví frontu a rozjede kampaň."""
        logger.info("Spouštím roční re-verifikační kampaň")
        await self.ensure_ready()

        if self.db_pool is None:
            logger.warning("start_yearly_purge: db_pool je None, frontu nelze sestavit")
            return

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return

        try:
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch("SELECT id FROM users WHERE activity = 1")
        except Exception as e:
            logger.error(f"start_yearly_purge: načtení ověřených selhalo: {e}")
            return

        self.purge_queue = []
        for row in rows:
            member = guild.get_member(int(row["id"]))
            if member and not self.is_protected(member):
                self.purge_queue.append(int(row["id"]))

        self.purge_in_progress = True
        await self._persist_state(started=True)
        try:
            await ReverificationQueries.save_state(
                self.db_pool,
                campaign=self.campaign,
                in_progress=True,
                queue=self.purge_queue,
                total=len(self.purge_queue),
                processed=0,
            )
        except Exception as e:
            logger.warning(f"Celkový počet se nepodařilo uložit: {e}")

        logger.info(f"Fronta sestavena: {len(self.purge_queue)} lidí")

        managed = sso_managed_role_ids(self.config)
        role_names = []
        for rid in managed:
            role = guild.get_role(rid)
            role_names.append(role.name if role else str(rid))

        await self._log_admin(
            "Re-verifikace zahájena",
            f"Začíná odebírání ověření **{len(self.purge_queue)}** lidem.",
            LogLevel.WARNING,
            {
                "Kampaň": self.campaign,
                "Celkem": str(len(self.purge_queue)),
                "Odebírané role": ", ".join(role_names) or "—",
                "Dávka": f"{BATCH_SIZE} / {BATCH_INTERVAL_MINUTES} min",
                "Odhad": f"{estimate_purge_minutes(len(self.purge_queue))} min",
            },
        )

    async def send_reverification_warnings(self):
        """Upozornění 30 dní předem."""
        await self.ensure_ready()
        if self.db_pool is None:
            logger.warning("send_reverification_warnings: db_pool je None, přeskočeno")
            return

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return

        cutoff = datetime.now(UTC) - timedelta(days=335)  # ~11 měsíců

        try:
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id FROM users WHERE activity = 1 "
                    "AND (verified_at IS NULL OR verified_at < $1)",
                    cutoff,
                )
        except Exception as e:
            logger.error(f"send_reverification_warnings: dotaz selhal: {e}")
            return

        embed = discord.Embed(
            title="⚠️ Ověření brzy vyprší / Verification expiring soon",
            description=(
                "Tvoje ověření VŠB účtu vyprší za **30 dní**.\n"
                "Ověř se prosím do 1. srpna a nic neztratíš.\n\n"
                "*Your VSB verification expires in **30 days**. Please re-verify "
                "before August 1st.*"
            ),
            color=discord.Color.yellow(),
            timestamp=datetime.now(UTC),
        )
        embed.add_field(
            name="Kde? / Where?",
            value=f"<#{self.config.verification_channel_id}>",
            inline=False,
        )

        notified = 0
        for row in rows:
            member = guild.get_member(int(row["id"]))
            if member and not self.is_protected(member):
                if await self.notify_user(int(row["id"]), embed) == "dm":
                    notified += 1
                await asyncio.sleep(DM_DELAY_S)

        logger.info(f"Odesláno {notified} upozornění na blížící se re-verifikaci")
        await self._log_admin(
            "Upozornění 30 dní předem odesláno",
            f"Doručeno **{notified}** lidem.",
            LogLevel.INFO,
            {"Kampaň": self.campaign},
        )

    # ------------------------------------------------------------------ #
    # Slash příkazy
    # ------------------------------------------------------------------ #

    @auth.command(name="force_reverify", description="Vyžádat nové ověření od uživatele")
    @app_commands.describe(
        user="Konkrétní uživatel",
        all_users="Vyžádat po VŠECH (nebezpečné!)",
    )
    async def force_reverify(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
        all_users: bool = False,
    ):
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná. / Database is unavailable.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()

        if all_users:
            await interaction.followup.send(
                "⚠️ Spouštím re-verifikaci pro všechny…", ephemeral=True
            )
            self.campaign = current_campaign()
            await self.start_yearly_purge()
            await self._log_admin(
                "Re-verifikace spuštěna ručně",
                f"<@{interaction.user.id}> spustil kampaň pro všechny.",
                LogLevel.WARNING,
                {"Spustil": f"<@{interaction.user.id}>", "Kampaň": self.campaign},
            )

        elif user:
            if self.is_protected(user):
                await interaction.followup.send(
                    f"⚠️ {user.mention} má chráněnou roli — ověření se neodebírá.",
                    ephemeral=True,
                )
                return

            await self.remove_verification(user)
            method = await self.notify_user(user.id, self._reverify_embed(forced_by_staff=True))
            hint = (
                "Výzva doručena do DM."
                if method == "dm"
                else "⚠️ DM neprošlo (zavřené soukromé zprávy) — dej mu vědět jinak."
            )
            await interaction.followup.send(
                f"Ověření odebráno uživateli {user.mention}. {hint}", ephemeral=True
            )
            await self._log_admin(
                "Vyžádáno nové ověření",
                f"<@{interaction.user.id}> odebral ověření uživateli <@{user.id}>.",
                LogLevel.WARNING,
                {
                    "Uživatel": f"<@{user.id}>",
                    "Provedl": f"<@{interaction.user.id}>",
                    "Doručení": method,
                },
            )

        else:
            await interaction.followup.send(
                "Zadej uživatele, nebo použij all_users=True", ephemeral=True
            )

    @auth.command(name="user_cas_info", description="Zobrazit CAS atributy uživatele")
    @app_commands.describe(user="Uživatel")
    async def user_cas_info(self, interaction: discord.Interaction, user: discord.Member):
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná. / Database is unavailable.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            async with self.db_pool.acquire() as conn:
                record = await conn.fetchrow("SELECT * FROM users WHERE id = $1", user.id)
        except Exception as e:
            logger.error(f"user_cas_info: dotaz pro {user.id} selhal: {e}")
            await interaction.followup.send(
                "❌ Nepodařilo se načíst data z databáze. / Failed to load data.",
                ephemeral=True,
            )
            return

        if not record:
            await interaction.followup.send(
                "Uživatel není v databázi (neověřený). / User not found in database.",
                ephemeral=True,
            )
            return

        import json as _json

        row = dict(record)

        embed = discord.Embed(
            title=f"CAS Info: {user.name}", color=discord.Color.blue(), timestamp=datetime.now(UTC)
        )
        embed.add_field(name="Discord ID", value=str(row.get("id")), inline=True)
        embed.add_field(name="VŠB login", value=row.get("login") or "N/A", inline=True)
        embed.add_field(
            name="Stav",
            value="✅ Ověřený" if row.get("activity") == 1 else "❌ Neověřený",
            inline=True,
        )
        embed.add_field(
            name="Typ", value="Zaměstnanec" if row.get("type") == 2 else "Student", inline=True
        )
        embed.add_field(name="Jméno", value=row.get("real_name") or "N/A", inline=False)

        verified_at = row.get("verified_at")
        if verified_at and hasattr(verified_at, "strftime"):
            embed.add_field(
                name="Ověřeno", value=verified_at.strftime("%Y-%m-%d %H:%M UTC"), inline=True
            )

        # Čeká na vrácení rolí?
        try:
            pending = await ReverificationQueries.get_pending(self.db_pool, user.id)
            if pending:
                names = []
                for rid in pending:
                    r = interaction.guild.get_role(rid) if interaction.guild else None
                    names.append(r.name if r else str(rid))
                embed.add_field(
                    name="Čeká na vrácení",
                    value=", ".join(names)[:1024],
                    inline=False,
                )
        except Exception as e:
            logger.warning(f"user_cas_info: zálohu se nepodařilo načíst: {e}")

        attrs = row.get("attributes")
        if attrs:
            if isinstance(attrs, str):
                try:
                    attrs = _json.loads(attrs)
                except (_json.JSONDecodeError, TypeError):
                    attrs = None
            if isinstance(attrs, dict):
                for field_name in ("mail", "eduPersonAffiliation", "groups", "cn"):
                    if field_name in attrs:
                        value = attrs[field_name]
                        if isinstance(value, list):
                            value = ", ".join(str(v) for v in value)
                        if value:
                            embed.add_field(name=field_name, value=str(value)[:1024], inline=False)

        await interaction.followup.send(embed=embed, ephemeral=True)

    @auth.command(name="restore_roles", description="Ručně vrátit zazálohované role")
    @app_commands.describe(user="Uživatel")
    async def restore_roles(self, interaction: discord.Interaction, user: discord.Member):
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()

        pending = await ReverificationQueries.get_pending(self.db_pool, user.id)
        if pending is None:
            await interaction.followup.send(
                f"Pro {user.mention} není žádná záloha rolí.", ephemeral=True
            )
            return

        restored = await self.restore_user_roles(user, via="staff")
        if restored:
            await interaction.followup.send(
                f"Vráceno {len(restored)} rolí uživateli {user.mention}: " f"{', '.join(restored)}",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"Záloha pro {user.mention} uzavřena, ale žádnou roli nešlo vrátit "
                "(už je má, nebo role neexistují).",
                ephemeral=True,
            )
        await self._log_admin(
            "Role vráceny ručně",
            f"<@{interaction.user.id}> vrátil role uživateli <@{user.id}>.",
            LogLevel.INFO,
            {
                "Uživatel": f"<@{user.id}>",
                "Provedl": f"<@{interaction.user.id}>",
                "Role": ", ".join(restored) or "—",
            },
        )

    @auth.command(name="purge_status", description="Stav re-verifikační kampaně")
    async def purge_status(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()

        embed = discord.Embed(
            title="Stav re-verifikace",
            color=discord.Color.orange() if self.purge_in_progress else discord.Color.green(),
            timestamp=datetime.now(UTC),
        )
        embed.add_field(
            name="Stav",
            value="🔄 Probíhá" if self.purge_in_progress else "✅ Nečinná",
            inline=True,
        )
        embed.add_field(name="Kampaň", value=self.campaign, inline=True)
        embed.add_field(name="Ve frontě", value=str(len(self.purge_queue)), inline=True)

        if self.db_pool is not None:
            try:
                restores = await ReverificationQueries.restore_stats(self.db_pool, self.campaign)
                notices = await ReverificationQueries.notice_stats(self.db_pool, self.campaign)
                optouts = await ReverificationQueries.optout_stats(self.db_pool, self.campaign)
                embed.add_field(
                    name="Vráceno",
                    value=(
                        f"SSO: **{restores.get('sso', 0)}**\n"
                        f"Host/Absolvent: **{restores.get('claim', 0)}**\n"
                        f"Ručně: **{restores.get('staff', 0)}**\n"
                        f"Čeká: **{restores.get('pending', 0)}**"
                    ),
                    inline=True,
                )
                embed.add_field(
                    name="Doručení",
                    value=(
                        f"DM: **{notices.get('dm', 0)}**\n"
                        f"Nedoručitelných: **{notices.get('unreachable', 0)}**"
                    ),
                    inline=True,
                )
                if optouts:
                    embed.add_field(
                        name="Místo ověření si vzali",
                        value="\n".join(f"{k}: **{v}**" for k, v in optouts.items()),
                        inline=True,
                    )
            except Exception as e:
                logger.warning(f"purge_status: statistiky se nepodařilo načíst: {e}")
                embed.add_field(name="Statistiky", value="⚠️ nedostupné", inline=False)

        if self.purge_in_progress and self.purge_queue:
            embed.add_field(
                name="Odhad dokončení",
                value=f"{estimate_purge_minutes(len(self.purge_queue))} min",
                inline=True,
            )

        await interaction.followup.send(embed=embed, ephemeral=True)

    @auth.command(
        name="remind_unreachable",
        description="Veřejně připomenout těm, komu neprošlo DM",
    )
    async def remind_unreachable(self, interaction: discord.Interaction):
        """Ruční spuštění veřejné připomínky.

        Existuje kvůli srpnu 2026: kampaň proběhla se starým doručováním a
        1 123 lidí nedostalo nic. Tohle je způsob, jak je oslovit zpětně,
        aniž by se musela kampaň spouštět znovu.
        """
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        await self.ensure_ready()
        sent = await self.announce_unreachable()
        await interaction.followup.send(
            (
                f"Připomenuto **{sent}** lidem v <#{self.config.verification_channel_id}>."
                if sent
                else "Nikoho k připomenutí — buď všem prošlo DM, nebo už na serveru nejsou."
            ),
            ephemeral=True,
        )

    @auth.command(
        name="setup",
        description="Vyvěsit ověřovací zprávu s VŠB SSO tlačítkem",
    )
    async def setup_verification(self, interaction: discord.Interaction):
        """Vyvěsí SSO ověřovací zprávu (staff)."""
        from bot.services.service_loader import get_onboarding

        onboarding = get_onboarding()
        if not onboarding:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Verification Commands",
                    error=Exception("Onboarding service not available"),
                    context=f"setup_verification command by {interaction.user.id}",
                )
            return await interaction.response.send_message(
                "❌ Onboarding služba není dostupná.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)

        try:
            await onboarding.ensure_verification_message(self.bot)
            await self._log_admin(
                "Ověřovací zpráva vyvěšena",
                f"<@{interaction.user.id}> vyvěsil ověřovací zprávu.",
                LogLevel.SUCCESS,
                {
                    "Příkaz": "/auth setup",
                    "Provedl": f"<@{interaction.user.id}>",
                    "Kanál": f"<#{self.config.verification_channel_id}>",
                },
            )
            await interaction.followup.send("✅ Ověřovací zpráva vyvěšena", ephemeral=True)
        except Exception as e:
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Verification Commands",
                    error=e,
                    context=f"setup_verification selhal — spustil {interaction.user.id}",
                )
            await interaction.followup.send(
                f"❌ Ověřovací zprávu se nepodařilo vyvěsit: {e}", ephemeral=True
            )


async def setup(bot):
    """Vstupní bod rozšíření — záměrně nic nedělá.

    ``AuthManagementCog`` potřebuje ``db_pool``, ``config`` a ``embed_logger``,
    které přes holý ``load_extension(bot)`` nejsou k dispozici. Cog se proto
    vytváří explicitně v ``service_loader.py``. Tenhle stub existuje jen aby
    ``load_extension`` nevyhodil „no setup function"; cog **nepřidává** (to by
    zdvojilo registraci příkazů).
    """
    logger.debug(
        "auth_management_cog.setup() zavolán přes load_extension; cog se načítá "
        "explicitně v service_loader.py, takže tohle je no-op."
    )
