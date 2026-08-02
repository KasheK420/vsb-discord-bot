"""
Testy pro opravu re-verifikační kampaně (2026-08).

Kampaň v srpnu 2026 dopadla špatně ze tří důvodů a každý z nich má tady svůj
test, aby se nemohl vrátit:

  * `sso_managed_role_ids`  — purge smí odebrat jen role, které ověření
                              uděluje. Dřív bral všechno kromě chráněných,
                              takže lidé přišli i o fakultu, ročník a herní role.
  * `should_start_campaign` — kampaň se nesmí rozjet podruhé po restartu bota
                              v tentýž den; jinak znovu oholí ty, kdo se to
                              ráno zrovna ověřili.
  * `next_wave_action`      — kampaň jede po vlnách s odstupem a po pilotní
                              vlně se sama zastaví; celá nesmí projet za noc.
  * `discord_log_policy`    — co má jít do Discordu a co stačí na web.
  * `IncidentTracker`       — incident až při opakování, ne při první chybě.

Nic z toho nesahá na Discord ani na databázi, takže to běží bez fixtur.

Spouštět z kořene repa:
    .venv/Scripts/python.exe -m pytest tests/test_reverification.py -v
"""

import os
import sys
from datetime import UTC, datetime, timedelta
from typing import ClassVar

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.auth_management_cog import (  # noqa: E402
    next_wave_action,
    should_start_campaign,
    sso_managed_role_ids,
    wave_size_for,
)
from bot.database.queries.reverification_queries import current_campaign  # noqa: E402
from bot.services.incident_service import IncidentTracker, fingerprint  # noqa: E402
from bot.services.logging_service import LogCategory, LogLevel, discord_log_policy  # noqa: E402


class FakeConfig:
    """Minimální config s ID rolí, jaká má VŠB Discord."""

    student_role_id = 691417700949295114
    teacher_role_id = 689909803119935665
    erasmus_role_id = 690947461992284211
    admin_role_id = 689908370018402343
    host_role_id = 690325052658548756
    absolvent_role_id = 690325135542190091
    # Fakulty, ročníky, studijní forma — self-role z /selfrole_classes.
    classes_role_ids: ClassVar[list[int]] = [
        689898671365554288,
        689898703577940103,
        689898753565655105,
        690223264802275484,
        690223064276926544,
        690947461992284211,
    ]


# --------------------------------------------------------------------------- #
# sso_managed_role_ids — rozsah odebíraných rolí
# --------------------------------------------------------------------------- #


def test_removes_exactly_the_roles_verification_grants():
    """Symetrie: odebíráme přesně to, co `assign_discord_role` uděluje."""
    ids = sso_managed_role_ids(FakeConfig())
    assert ids == {FakeConfig.student_role_id, FakeConfig.teacher_role_id}


def test_self_roles_are_never_touched():
    """Fakulta, ročník a Erasmus jsou volba uživatele, ne důsledek ověření.

    Tohle je regrese na jádro srpnového průšvihu: `remove_verification` bral
    všechny role kromě chráněných, takže lidem mizely role, které jim ověření
    nikdy nedalo.
    """
    ids = sso_managed_role_ids(FakeConfig())
    for role_id in FakeConfig.classes_role_ids:
        assert role_id not in ids
    assert FakeConfig.erasmus_role_id not in ids


def test_extra_role_ids_from_env_are_honoured(monkeypatch):
    """Únikový východ pro případ, že se okruh rolí rozšíří."""
    monkeypatch.setenv("REVERIFY_EXTRA_ROLE_IDS", "111,222")
    ids = sso_managed_role_ids(FakeConfig())
    assert {111, 222} <= ids


def test_extra_role_ids_ignore_junk(monkeypatch):
    """Prázdné hodnoty, nuly a nesmysly se tiše zahazují, ne aby to spadlo."""
    monkeypatch.setenv("REVERIFY_EXTRA_ROLE_IDS", " , 0, abc, 333 ,")
    ids = sso_managed_role_ids(FakeConfig())
    assert 333 in ids
    assert 0 not in ids


def test_missing_role_ids_do_not_crash():
    """Nenastavené role (None/0) v množině nemají co dělat."""

    class Empty:
        student_role_id = 0
        teacher_role_id = None

    assert sso_managed_role_ids(Empty()) == set()


# --------------------------------------------------------------------------- #
# should_start_campaign — kampaň jen jednou
# --------------------------------------------------------------------------- #

AUG1 = datetime(2026, 8, 1, 23, 45, tzinfo=UTC)
AUG2 = datetime(2026, 8, 2, 10, 0, tzinfo=UTC)
JUL1 = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)


def test_starts_on_august_first_with_no_prior_state():
    assert should_start_campaign(AUG1, None, "2026-08") is True


def test_does_not_start_on_other_days():
    assert should_start_campaign(AUG2, None, "2026-08") is False
    assert should_start_campaign(JUL1, None, "2026-07") is False


def test_does_not_restart_after_bot_restart_same_day():
    """Regrese: tohle je chyba, která by 1. 8. oholila i ty, kdo se ověřili.

    Původní kód se ptal jen na `not purge_in_progress`. Když purge doběhl a bot
    se pak restartoval, `daily_check` se spustil hned po startu, podmínku
    splnil a rozjel kampaň znovu — proti lidem s čerstvě vrácenou rolí.
    """
    finished = {"campaign": "2026-08", "in_progress": False}
    assert should_start_campaign(AUG1, finished, "2026-08") is False


def test_does_not_start_while_already_running():
    running = {"campaign": "2026-08", "in_progress": True}
    assert should_start_campaign(AUG1, running, "2026-08") is False


def test_starts_again_next_year():
    """Loňská dokončená kampaň letošní neblokuje."""
    last_year = {"campaign": "2025-08", "in_progress": False}
    assert should_start_campaign(AUG1, last_year, "2026-08") is True


def test_current_campaign_format():
    assert current_campaign(datetime(2026, 8, 2)) == "2026-08"
    assert current_campaign(datetime(2027, 12, 31)) == "2027-12"


# --------------------------------------------------------------------------- #
# discord_log_policy — Discord vs web
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "category,level",
    [
        (LogCategory.SYSTEM, LogLevel.ERROR),
        (LogCategory.ECONOMY, LogLevel.CRITICAL),
        (LogCategory.MEMBER, LogLevel.WARNING),
        (LogCategory.SECURITY, LogLevel.INFO),
        (LogCategory.MODERATION, LogLevel.INFO),
        (LogCategory.AUTH, LogLevel.INFO),
    ],
)
def test_essential_keeps_what_needs_attention(category, level):
    assert discord_log_policy(category, level, "essential") is True


@pytest.mark.parametrize(
    "category",
    [
        LogCategory.SERVER,
        LogCategory.ECONOMY,
        LogCategory.MEMBER,
        LogCategory.AI,
        LogCategory.COMMAND,
    ],
)
def test_essential_drops_routine_chatter(category):
    """Běžný provoz do Discordu nepatří — na to je web."""
    assert discord_log_policy(category, LogLevel.INFO, "essential") is False
    assert discord_log_policy(category, LogLevel.SUCCESS, "essential") is False


def test_full_profile_keeps_everything():
    assert discord_log_policy(LogCategory.SERVER, LogLevel.INFO, "full") is True


def test_minimal_profile_keeps_only_failures():
    assert discord_log_policy(LogCategory.AUTH, LogLevel.INFO, "minimal") is False
    assert discord_log_policy(LogCategory.AUTH, LogLevel.ERROR, "minimal") is True
    assert discord_log_policy(LogCategory.SERVER, LogLevel.WARNING, "minimal") is False


def test_unknown_profile_falls_back_to_essential():
    """Překlep v env nesmí potichu zapnout `full` ani všechno vypnout."""
    assert discord_log_policy(LogCategory.SERVER, LogLevel.INFO, "nesmysl") is False
    assert discord_log_policy(LogCategory.SERVER, LogLevel.ERROR, "nesmysl") is True
    assert discord_log_policy(LogCategory.SERVER, LogLevel.ERROR, "") is True


# --------------------------------------------------------------------------- #
# IncidentTracker — incident až při opakování
# --------------------------------------------------------------------------- #


def test_single_error_raises_no_incident():
    """Jedna chyba se stane. To není incident."""
    tracker = IncidentTracker(threshold=3, window_s=60, cooldown_s=600)
    assert tracker.record("abc", now=1000.0) is False


def test_incident_raised_at_threshold():
    tracker = IncidentTracker(threshold=3, window_s=60, cooldown_s=600)
    assert tracker.record("abc", now=1000.0) is False
    assert tracker.record("abc", now=1001.0) is False
    assert tracker.record("abc", now=1002.0) is True


def test_hits_outside_window_do_not_count():
    """Tři chyby za tři hodiny nejsou hořící server."""
    tracker = IncidentTracker(threshold=3, window_s=60, cooldown_s=600)
    tracker.record("abc", now=1000.0)
    tracker.record("abc", now=1100.0)
    assert tracker.record("abc", now=1200.0) is False


def test_cooldown_suppresses_repeat_alerts():
    """Upozornění se nesmí stát tím spamem, před kterým chrání."""
    tracker = IncidentTracker(threshold=2, window_s=60, cooldown_s=600)
    tracker.record("abc", now=1000.0)
    assert tracker.record("abc", now=1001.0) is True
    tracker.record("abc", now=1002.0)
    assert tracker.record("abc", now=1003.0) is False


def test_alert_possible_again_after_cooldown():
    tracker = IncidentTracker(threshold=2, window_s=60, cooldown_s=600)
    tracker.record("abc", now=1000.0)
    assert tracker.record("abc", now=1001.0) is True
    tracker.record("abc", now=2000.0)
    assert tracker.record("abc", now=2001.0) is True


def test_distinct_fingerprints_are_independent():
    tracker = IncidentTracker(threshold=2, window_s=60, cooldown_s=600)
    tracker.record("abc", now=1000.0)
    assert tracker.record("xyz", now=1001.0) is False


def test_prune_drops_stale_fingerprints():
    tracker = IncidentTracker(threshold=2, window_s=60, cooldown_s=600)
    tracker.record("abc", now=1000.0)
    assert tracker.prune(now=1000.0) == 0
    assert tracker.prune(now=100_000.0) == 1


# --------------------------------------------------------------------------- #
# fingerprint — stabilní napříč restarty
# --------------------------------------------------------------------------- #


def test_fingerprint_is_stable():
    """Na rozdíl od `hash()` nesmí záviset na PYTHONHASHSEED."""
    a = fingerprint("Auth", "ValueError", "něco se pokazilo")
    b = fingerprint("Auth", "ValueError", "něco se pokazilo")
    assert a == b
    assert len(a) == 12


def test_fingerprint_ignores_variable_ids():
    """Táž chyba s jiným ID uživatele je pořád táž chyba.

    Bez setření čísel by každý výskyt měl vlastní otisk a práh incidentu by se
    nikdy nepřekročil.
    """
    a = fingerprint("Auth", "KeyError", "user 123456789 not found")
    b = fingerprint("Auth", "KeyError", "user 987654321 not found")
    assert a == b


def test_fingerprint_separates_different_errors():
    a = fingerprint("Auth", "KeyError", "user not found")
    b = fingerprint("Auth", "TimeoutError", "user not found")
    c = fingerprint("Economy", "KeyError", "user not found")
    assert len({a, b, c}) == 3


# --------------------------------------------------------------------------- #
# Vlny — omezení blast radiusu
# --------------------------------------------------------------------------- #

WAVE_T0 = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)


def test_pilot_wave_is_smaller_than_the_rest():
    """Nultá vlna je pilotní.

    Kdyby byla stejně velká jako ostatní, ztratil by kontrolní bod smysl —
    smyslem je, aby na pripadnou chybu doplatilo padesat lidi, ne tri tisice.
    """
    assert wave_size_for(0, pilot_size=50, size=250) == 50
    assert wave_size_for(1, pilot_size=50, size=250) == 250
    assert wave_size_for(7, pilot_size=50, size=250) == 250


def test_wave_size_never_zero():
    """Nula by znamenala vlnu, která nikoho neosloví a kampaň by stála."""
    assert wave_size_for(0, pilot_size=0, size=0) == 1


def test_paused_campaign_does_nothing():
    """Pauza má přednost před vším ostatním."""
    assert (
        next_wave_action(
            WAVE_T0,
            paused=True,
            queue_len=500,
            wave_remaining=100,
            wave_started_at=None,
        )
        == "paused"
    )


def test_empty_queue_is_done():
    assert (
        next_wave_action(WAVE_T0, paused=False, queue_len=0, wave_remaining=0, wave_started_at=None)
        == "done"
    )


def test_running_wave_continues():
    assert (
        next_wave_action(
            WAVE_T0, paused=False, queue_len=500, wave_remaining=40, wave_started_at=WAVE_T0
        )
        == "continue"
    )


def test_first_wave_starts_immediately():
    assert (
        next_wave_action(
            WAVE_T0, paused=False, queue_len=500, wave_remaining=0, wave_started_at=None
        )
        == "start"
    )


def test_next_wave_waits_for_the_interval():
    """Mezi vlnami musí být odstup — to je ten čas na všimnutí si problému."""
    later = WAVE_T0 + timedelta(hours=5)
    assert (
        next_wave_action(
            later,
            paused=False,
            queue_len=500,
            wave_remaining=0,
            wave_started_at=WAVE_T0,
            interval_hours=24,
        )
        == "wait"
    )


def test_next_wave_starts_after_the_interval():
    later = WAVE_T0 + timedelta(hours=24, minutes=1)
    assert (
        next_wave_action(
            later,
            paused=False,
            queue_len=500,
            wave_remaining=0,
            wave_started_at=WAVE_T0,
            interval_hours=24,
        )
        == "start"
    )


def test_whole_campaign_cannot_run_in_one_night():
    """Regrese na srpen 2026: 3 083 lidí za jednu noc.

    Simuluje běh vln nad frontou a kontroluje, že se za prvních 24 hodin
    osloví jen pilotní vlna — a že se pak čeká.
    """
    queue = 3083
    wave_remaining = 0
    started = None
    osloveno = 0
    now = WAVE_T0

    for _ in range(500):  # dost iterací na celý den po pěti minutách
        action = next_wave_action(
            now,
            paused=False,
            queue_len=queue,
            wave_remaining=wave_remaining,
            wave_started_at=started,
            interval_hours=24,
        )
        if action == "start":
            wave_remaining = min(wave_size_for(0, pilot_size=50, size=250), queue)
            started = now
        elif action == "continue":
            take = min(100, wave_remaining, queue)
            queue -= take
            wave_remaining -= take
            osloveno += take
        now += timedelta(minutes=5)
        if (now - WAVE_T0) >= timedelta(hours=23):
            break

    assert osloveno == 50, f"za prvni den melo byt osloveno 50 lidi, bylo {osloveno}"
    assert queue == 3033


# --------------------------------------------------------------------------- #
# Mines — bezrizikové první políčko
# --------------------------------------------------------------------------- #


def test_mines_prvni_pole_nevyplaci():
    """Regrese: první odhalení v Mines je zadarmo, takže za něj nesmí být výhra.

    Miny se rozmisťují až PO prvním kliknutí a právě kliknuté pole vynechávají,
    takže první tah je se 100% jistotou bezpečný. Původní vzorec ale počítal
    survival přes všech 25 polí a vyplácel (1-edge)*25/(25-mines). Při 8 minách
    to bylo 1,41: vsadit 1 000, kliknout jednou a vybrat 1 411 — garantovaný
    zisk bez rizika, opakovatelný donekonečna.
    """
    from bot.cogs.casino_cog import MinesView

    for mines in (1, 2, 3, 5, 8):
        view = MinesView.__new__(MinesView)
        view.SIZE = 5
        view.mines = mines
        view.safe_count = 1
        assert view._multiplier() == 1.0, f"mines={mines}: první pole nesmí vydělávat"


def test_mines_ma_zapornou_ev_pro_hrace():
    """Kasino musí mít marži — jinak je hra nekonečný zdroj bodů.

    Pro každý počet min a každý počet odhalených polí platí:
    EV = P(přežití) × výplata <= sázka.
    """
    from bot.cogs.casino_cog import MinesView

    for mines in (1, 2, 3, 5, 8):
        for safe in range(1, 25 - mines):
            view = MinesView.__new__(MinesView)
            view.SIZE = 5
            view.mines = mines
            view.safe_count = safe

            # Skutečná pravděpodobnost, že se hráč dostal na `safe` polí:
            # první je zadarmo, riziko začíná druhým polem z 24 neznámých.
            survival = 1.0
            for i in range(safe - 1):
                survival *= (24 - mines - i) / (24 - i)

            ev = survival * view._multiplier()
            assert ev <= 1.0 + 1e-9, f"mines={mines} safe={safe}: EV={ev:.4f} > 1.0"


# --------------------------------------------------------------------------- #
# Ochrana zálohy a rozsahu — regrese z revize 2026-08-02
# --------------------------------------------------------------------------- #


class FakeRole:
    def __init__(self, rid, name="role"):
        self.id = rid
        self.name = name


class FakePerms:
    def __init__(self, administrator=False, manage_guild=False, ban_members=False):
        self.administrator = administrator
        self.manage_guild = manage_guild
        self.ban_members = ban_members


class FakeMember:
    def __init__(self, roles=(), perms=None):
        self.id = 42
        self.roles = list(roles)
        self.guild_permissions = perms or FakePerms()


def _cog_with_protected(protected):
    """AuthManagementCog bez konstruktoru — jen s tím, co `is_protected` čte."""
    from bot.cogs.auth_management_cog import AuthManagementCog

    cog = AuthManagementCog.__new__(AuthManagementCog)
    cog.protected_roles = set(protected)
    return cog


def test_moderator_bez_nakonfigurovane_role_je_chraneny():
    """Regrese: MODERATOR_ROLE_ID i VIP_ROLE_ID mají v configu default "0".

    `_clean_role_id_set` nulu zahodí, takže na produkčním configu obsahovalo
    `protected_roles` jen admin/host/absolvent — a každý moderátor i VIP bez
    nakonfigurované role by skončil ve frontě na odebrání ověření.
    `is_admin` fallback na Discord oprávnění měl, `is_protected` ne.
    """
    cog = _cog_with_protected({111})
    moderator = FakeMember(roles=[FakeRole(999)], perms=FakePerms(ban_members=True))
    assert cog.is_protected(moderator) is True


def test_admin_bez_role_je_chraneny():
    cog = _cog_with_protected({111})
    admin = FakeMember(roles=[FakeRole(999)], perms=FakePerms(administrator=True))
    assert cog.is_protected(admin) is True


def test_bezny_clen_chraneny_neni():
    """Pojistka nesmí chránit všechny — to by kampaň zrušila úplně."""
    cog = _cog_with_protected({111})
    clen = FakeMember(roles=[FakeRole(999)], perms=FakePerms())
    assert cog.is_protected(clen) is False


def test_clen_s_chranenou_roli_je_chraneny():
    cog = _cog_with_protected({111})
    assert cog.is_protected(FakeMember(roles=[FakeRole(111)])) is True


# --------------------------------------------------------------------------- #
# Tempo rozesílání — po karanténě od Discordu (2026-08-03)
# --------------------------------------------------------------------------- #


def test_tempo_je_pod_hranici_hromadne_rozesilky():
    """Regrese na to nejdražší, co se dnes stalo.

    Srpnová kampaň rozeslala 3 298 DM za čtyři hodiny. Po zhruba 1 830 z nich
    **Discord bota zavřel do karantény za spam** (chyba 20026) a od 3. hodiny
    ranní neprošla ani jedna zpráva — z toho 1 123 lidí, o kterých jsme si
    mysleli, že mají zavřené DM.

    Test hlídá strop, ne konkrétní čísla: kdyby někdo v budoucnu vlnu zvětšil
    nebo rozestup zkrátil, musí to být vědomé rozhodnutí, ne překlep.
    """
    import bot.cogs.auth_management_cog as mod

    dm_za_den = mod.WAVE_SIZE * (24.0 / mod.WAVE_INTERVAL_HOURS)
    assert dm_za_den <= 150, f"{dm_za_den:.0f} DM/den je moc — srpen shořel na 3 298 za noc"
    assert mod.DM_DELAY_S >= 3.0, "rozestup pod 3 s už vypadá jako hromadná rozesílka"
    assert mod.PILOT_WAVE_SIZE <= mod.WAVE_SIZE


def test_pilotni_vlna_je_mensi_nez_bezna():
    import bot.cogs.auth_management_cog as mod

    assert wave_size_for(0) < wave_size_for(1)
