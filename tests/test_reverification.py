"""
Tests for the re-verification campaign fix (2026-08).

The August 2026 campaign went wrong for three reasons, and each of them has its
own test here so it cannot come back:

  * `sso_managed_role_ids`  - the purge may remove only roles that verification
                              grants. It used to take everything except protected
                              roles, so people also lost faculty, year and game roles.
  * `should_start_campaign` - the campaign must not start a second time after a
                              bot restart on the same day; otherwise it strips
                              again those who had just verified that morning.
  * `next_wave_action`      - the campaign runs in spaced-out waves and stops by
                              itself after the pilot wave; it must not run
                              through entirely in one night.
  * `discord_log_policy`    - what goes to Discord and what is enough on the web.
  * `IncidentTracker`       - an incident only on repetition, not on the first error.

None of this touches Discord or the database, so it runs without fixtures.

Run from the repo root:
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

from bot.cogs.auth_management_cog import (
    next_wave_action,
    should_start_campaign,
    sso_managed_role_ids,
    wave_size_for,
)
from bot.database.queries.reverification_queries import current_campaign
from bot.services.incident_service import IncidentTracker, fingerprint
from bot.services.logging_service import LogCategory, LogLevel, discord_log_policy


class FakeConfig:
    """Minimal config with the role IDs the VŠB Discord has."""

    student_role_id = 691417700949295114
    teacher_role_id = 689909803119935665
    erasmus_role_id = 690947461992284211
    admin_role_id = 689908370018402343
    host_role_id = 690325052658548756
    absolvent_role_id = 690325135542190091
    # Faculties, years, study form - self-roles from /selfrole_classes.
    classes_role_ids: ClassVar[list[int]] = [
        689898671365554288,
        689898703577940103,
        689898753565655105,
        690223264802275484,
        690223064276926544,
        690947461992284211,
    ]


# --------------------------------------------------------------------------- #
# sso_managed_role_ids - scope of removed roles
# --------------------------------------------------------------------------- #


def test_removes_exactly_the_roles_verification_grants():
    """Symmetry: we remove exactly what `assign_discord_role` grants."""
    ids = sso_managed_role_ids(FakeConfig())
    assert ids == {FakeConfig.student_role_id, FakeConfig.teacher_role_id}


def test_self_roles_are_never_touched():
    """Faculty, year and Erasmus are the user's choice, not a result of verification.

    This is a regression test for the core of the August mess: `remove_verification`
    took all roles except protected ones, so people lost roles that verification
    never gave them.
    """
    ids = sso_managed_role_ids(FakeConfig())
    for role_id in FakeConfig.classes_role_ids:
        assert role_id not in ids
    assert FakeConfig.erasmus_role_id not in ids


def test_extra_role_ids_from_env_are_honoured(monkeypatch):
    """Escape hatch in case the set of roles grows."""
    monkeypatch.setenv("REVERIFY_EXTRA_ROLE_IDS", "111,222")
    ids = sso_managed_role_ids(FakeConfig())
    assert {111, 222} <= ids


def test_extra_role_ids_ignore_junk(monkeypatch):
    """Empty values, zeros and junk are silently dropped instead of crashing."""
    monkeypatch.setenv("REVERIFY_EXTRA_ROLE_IDS", " , 0, abc, 333 ,")
    ids = sso_managed_role_ids(FakeConfig())
    assert 333 in ids
    assert 0 not in ids


def test_missing_role_ids_do_not_crash():
    """Unset roles (None/0) do not belong in the set."""

    class Empty:
        student_role_id = 0
        teacher_role_id = None

    assert sso_managed_role_ids(Empty()) == set()


# --------------------------------------------------------------------------- #
# should_start_campaign - campaign only once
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
    """Regression: this bug would on Aug 1 strip even those who had verified.

    The original code checked only `not purge_in_progress`. When the purge finished
    and the bot then restarted, `daily_check` ran right after startup, met the
    condition and started the campaign again - against people with freshly
    restored roles.
    """
    finished = {"campaign": "2026-08", "in_progress": False}
    assert should_start_campaign(AUG1, finished, "2026-08") is False


def test_does_not_start_while_already_running():
    running = {"campaign": "2026-08", "in_progress": True}
    assert should_start_campaign(AUG1, running, "2026-08") is False


def test_starts_again_next_year():
    """Last year's finished campaign does not block this year's."""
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
    """Routine traffic does not belong in Discord - that is what the web is for."""
    assert discord_log_policy(category, LogLevel.INFO, "essential") is False
    assert discord_log_policy(category, LogLevel.SUCCESS, "essential") is False


def test_full_profile_keeps_everything():
    assert discord_log_policy(LogCategory.SERVER, LogLevel.INFO, "full") is True


def test_minimal_profile_keeps_only_failures():
    assert discord_log_policy(LogCategory.AUTH, LogLevel.INFO, "minimal") is False
    assert discord_log_policy(LogCategory.AUTH, LogLevel.ERROR, "minimal") is True
    assert discord_log_policy(LogCategory.SERVER, LogLevel.WARNING, "minimal") is False


def test_unknown_profile_falls_back_to_essential():
    """A typo in env must not silently enable `full` or turn everything off."""
    assert discord_log_policy(LogCategory.SERVER, LogLevel.INFO, "nesmysl") is False
    assert discord_log_policy(LogCategory.SERVER, LogLevel.ERROR, "nesmysl") is True
    assert discord_log_policy(LogCategory.SERVER, LogLevel.ERROR, "") is True


# --------------------------------------------------------------------------- #
# IncidentTracker - incident only on repetition
# --------------------------------------------------------------------------- #


def test_single_error_raises_no_incident():
    """A single error happens. That is not an incident."""
    tracker = IncidentTracker(threshold=3, window_s=60, cooldown_s=600)
    assert tracker.record("abc", now=1000.0) is False


def test_incident_raised_at_threshold():
    tracker = IncidentTracker(threshold=3, window_s=60, cooldown_s=600)
    assert tracker.record("abc", now=1000.0) is False
    assert tracker.record("abc", now=1001.0) is False
    assert tracker.record("abc", now=1002.0) is True


def test_hits_outside_window_do_not_count():
    """Three errors in three hours are not a server on fire."""
    tracker = IncidentTracker(threshold=3, window_s=60, cooldown_s=600)
    tracker.record("abc", now=1000.0)
    tracker.record("abc", now=1100.0)
    assert tracker.record("abc", now=1200.0) is False


def test_cooldown_suppresses_repeat_alerts():
    """The alert must not become the very spam it protects against."""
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
# fingerprint - stable across restarts
# --------------------------------------------------------------------------- #


def test_fingerprint_is_stable():
    """Unlike `hash()`, it must not depend on PYTHONHASHSEED."""
    a = fingerprint("Auth", "ValueError", "něco se pokazilo")
    b = fingerprint("Auth", "ValueError", "něco se pokazilo")
    assert a == b
    assert len(a) == 12


def test_fingerprint_ignores_variable_ids():
    """The same error with a different user ID is still the same error.

    Without erasing the numbers every occurrence would have its own fingerprint
    and the incident threshold would never be exceeded.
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
# Waves - limiting the blast radius
# --------------------------------------------------------------------------- #

WAVE_T0 = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)


def test_pilot_wave_is_smaller_than_the_rest():
    """Wave zero is the pilot.

    If it were as large as the others, the checkpoint would be pointless - the
    point is that a potential bug hurts fifty people, not three thousand.
    """
    assert wave_size_for(0, pilot_size=50, size=250) == 50
    assert wave_size_for(1, pilot_size=50, size=250) == 250
    assert wave_size_for(7, pilot_size=50, size=250) == 250


def test_wave_size_never_zero():
    """Zero would mean a wave that reaches nobody and the campaign would stall."""
    assert wave_size_for(0, pilot_size=0, size=0) == 1


def test_paused_campaign_does_nothing():
    """Pause takes precedence over everything else."""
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
    """There must be a gap between waves - that is the time to notice a problem."""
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
    """Regression for August 2026: 3,083 people in one night.

    Simulates waves running over the queue and checks that in the first 24 hours
    only the pilot wave is contacted - and that it then waits.
    """
    queue = 3083
    wave_remaining = 0
    started = None
    osloveno = 0
    now = WAVE_T0

    for _ in range(500):  # enough iterations for a whole day in five-minute steps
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
# Mines - risk-free first tile
# --------------------------------------------------------------------------- #


def test_mines_prvni_pole_nevyplaci():
    """Regression: the first reveal in Mines is free, so it must not pay out.

    Mines are placed only AFTER the first click and skip the clicked tile, so the
    first move is 100% safe. The original formula, however, computed survival
    over all 25 tiles and paid (1-edge)*25/(25-mines). With 8 mines that was
    1.41: bet 1,000, click once and cash out 1,411 - a guaranteed risk-free
    profit, repeatable forever.
    """
    from bot.cogs.casino_cog import MinesView

    for mines in (1, 2, 3, 5, 8):
        view = MinesView.__new__(MinesView)
        view.SIZE = 5
        view.mines = mines
        view.safe_count = 1
        assert view._multiplier() == 1.0, f"mines={mines}: první pole nesmí vydělávat"


def test_mines_ma_zapornou_ev_pro_hrace():
    """The casino must have a margin - otherwise the game is an endless source of points.

    For every number of mines and every number of revealed tiles:
    EV = P(survival) × payout <= bet.
    """
    from bot.cogs.casino_cog import MinesView

    for mines in (1, 2, 3, 5, 8):
        for safe in range(1, 25 - mines):
            view = MinesView.__new__(MinesView)
            view.SIZE = 5
            view.mines = mines
            view.safe_count = safe

            # Actual probability that the player reached `safe` tiles:
            # the first is free, risk starts with the second tile out of 24 unknown.
            survival = 1.0
            for i in range(safe - 1):
                survival *= (24 - mines - i) / (24 - i)

            ev = survival * view._multiplier()
            assert ev <= 1.0 + 1e-9, f"mines={mines} safe={safe}: EV={ev:.4f} > 1.0"


# --------------------------------------------------------------------------- #
# Backup and scope protection - regressions from the 2026-08-02 review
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
    """AuthManagementCog without the constructor - only with what `is_protected` reads."""
    from bot.cogs.auth_management_cog import AuthManagementCog

    cog = AuthManagementCog.__new__(AuthManagementCog)
    cog.protected_roles = set(protected)
    return cog


def test_moderator_bez_nakonfigurovane_role_je_chraneny():
    """Regression: MODERATOR_ROLE_ID and VIP_ROLE_ID both default to "0" in config.

    `_clean_role_id_set` drops the zero, so on the production config
    `protected_roles` contained only admin/host/absolvent - and every moderator
    and VIP without a configured role would end up in the verification-removal
    queue. `is_admin` had a fallback to Discord permissions, `is_protected` did not.
    """
    cog = _cog_with_protected({111})
    moderator = FakeMember(roles=[FakeRole(999)], perms=FakePerms(ban_members=True))
    assert cog.is_protected(moderator) is True


def test_admin_bez_role_je_chraneny():
    cog = _cog_with_protected({111})
    admin = FakeMember(roles=[FakeRole(999)], perms=FakePerms(administrator=True))
    assert cog.is_protected(admin) is True


def test_bezny_clen_chraneny_neni():
    """The safeguard must not protect everyone - that would cancel the campaign entirely."""
    cog = _cog_with_protected({111})
    clen = FakeMember(roles=[FakeRole(999)], perms=FakePerms())
    assert cog.is_protected(clen) is False


def test_clen_s_chranenou_roli_je_chraneny():
    cog = _cog_with_protected({111})
    assert cog.is_protected(FakeMember(roles=[FakeRole(111)])) is True


# --------------------------------------------------------------------------- #
# Send rate - after the Discord quarantine (2026-08-03)
# --------------------------------------------------------------------------- #


def test_tempo_je_pod_hranici_hromadne_rozesilky():
    """Regression for the most expensive thing that happened today.

    The August campaign sent 3,298 DMs in four hours. After roughly 1,830 of them
    **Discord quarantined the bot for spam** (error 20026) and from 3 a.m. not a
    single message got through - including 1,123 people we thought had their
    DMs closed.

    The test guards the ceiling, not specific numbers: if someone later enlarges
    the wave or shortens the gap, it has to be a conscious decision, not a typo.
    """
    import bot.cogs.auth_management_cog as mod

    dm_za_den = mod.WAVE_SIZE * (24.0 / mod.WAVE_INTERVAL_HOURS)
    assert dm_za_den <= 150, f"{dm_za_den:.0f} DM/den je moc — srpen shořel na 3 298 za noc"
    assert mod.DM_DELAY_S >= 3.0, "rozestup pod 3 s už vypadá jako hromadná rozesílka"
    assert mod.PILOT_WAVE_SIZE <= mod.WAVE_SIZE


def test_pilotni_vlna_je_mensi_nez_bezna():

    assert wave_size_for(0) < wave_size_for(1)
