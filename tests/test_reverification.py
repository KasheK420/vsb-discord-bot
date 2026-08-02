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
  * `discord_log_policy`    — co má jít do Discordu a co stačí na web.
  * `IncidentTracker`       — incident až při opakování, ne při první chybě.

Nic z toho nesahá na Discord ani na databázi, takže to běží bez fixtur.

Spouštět z kořene repa:
    .venv/Scripts/python.exe -m pytest tests/test_reverification.py -v
"""

import os
import sys
from datetime import UTC, datetime
from typing import ClassVar

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.cogs.auth_management_cog import (  # noqa: E402
    should_start_campaign,
    sso_managed_role_ids,
)
from bot.database.queries.reverification_queries import current_campaign  # noqa: E402
from bot.services.incident_service import IncidentTracker, fingerprint  # noqa: E402
from bot.services.logging_service import (  # noqa: E402
    LogCategory,
    LogLevel,
    discord_log_policy,
)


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
