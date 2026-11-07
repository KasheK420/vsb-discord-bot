"""
Bots must not take a user's verification away.

The CAS callback is single-use - whoever loads it first burns the ticket. Measured
in production on 2026-08-02: **Google Read Aloud** (an Android service that reads
pages aloud) fetches the callback URL a few seconds after the user.

    87 requests from Google-Read-Aloud
     └─ 86× response 500 (ticket already used)
     └─  1× response 200  ← the bot managed to be FIRST and consumed the ticket

That one case means the person got verified but saw "Authentication Failed" in
their browser. The other 86 raised a red alarm in the admin log for something that
was just the replay protection working - and thereby taught admins to ignore red
alerts.
"""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.webserver import is_bot_user_agent

# Real User-Agent from the production log that consumed the ticket.
GOOGLE_READ_ALOUD = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/138.0.0.0 Mobile Safari/537.36 (compatible; Google-Read-Aloud; "
    "+https://support.google.com/webmasters/answer/1061943)"
)

# Real browsers - these MUST pass, otherwise we take verification away from people.
PROHLIZECE = [
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/138.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:127.0) Gecko/20100101 Firefox/127.0",
]


def test_google_read_aloud_je_robot():
    """Regression for a specific production case."""
    assert is_bot_user_agent(GOOGLE_READ_ALOUD) is True


@pytest.mark.parametrize("ua", PROHLIZECE)
def test_skutecny_prohlizec_neni_robot(ua):
    """A false positive = the user cannot verify. That is worse than letting a
    bot through, so this test matters more than the one above it."""
    assert is_bot_user_agent(ua) is False, f"prohlížeč označen za robota: {ua[:60]}"


@pytest.mark.parametrize(
    "ua",
    [
        "curl/8.4.0",
        "Wget/1.21.4",
        "python-requests/2.31.0",
        "Python-urllib/3.11",
        "Discordbot/2.0 (+https://discordapp.com)",
        "facebookexternalhit/1.1",
        "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
        "Mozilla/5.0 AppleWebKit/537.36 HeadlessChrome/120.0.0.0 Safari/537.36",
    ],
)
def test_ostatni_roboti(ua):
    assert is_bot_user_agent(ua) is True


def test_prazdny_user_agent_je_robot():
    """A browser always identifies itself. An empty value on the callback is a script."""
    assert is_bot_user_agent("") is True
    assert is_bot_user_agent(None) is True


def test_handler_roboty_odmita_pred_zpracovanim():
    """The check must come BEFORE the auth service call, not after it.

    If it came after, the bot would manage to consume the ticket and the check
    would be too late - which is exactly the bug this test guards against.
    """
    import inspect

    from bot.utils.webserver import OAuthWebServer

    zdroj = inspect.getsource(OAuthWebServer.handle_callback)
    poz_kontroly = zdroj.find("is_bot_user_agent")
    poz_zpracovani = zdroj.find("process_cas_callback")
    assert poz_kontroly != -1, "handle_callback roboty vůbec nekontroluje"
    assert poz_zpracovani != -1
    assert poz_kontroly < poz_zpracovani, "kontrola robota je až za zpracováním callbacku"


# --------------------------------------------------------------------------- #
# Distinguishing failure causes + code for moderators
# --------------------------------------------------------------------------- #


def test_znovupouzity_ticket_neni_chyba_serveru():
    """400, not 500 - and above all: tell the person they may already BE verified.

    They used to get HTTP 500 and the sentence "Authentication could not be
    completed", even though often the page was just loaded a second time after a
    successful verification. A 500 also risks Cloudflare substituting its own
    error page.
    """
    from bot.utils.webserver import classify_callback_failure

    nadpis, telo, status = classify_callback_failure(ValueError("Ticket already used"))
    assert status == 400
    assert "v pořádku" in telo


def test_prosly_odkaz_je_chyba_klienta():
    from bot.utils.webserver import classify_callback_failure

    _, telo, status = classify_callback_failure(ValueError("Invalid state parameter"))
    assert status == 400
    assert "15 minut" in telo


def test_vypadek_skoly_je_502_a_rekne_ze_chyba_neni_u_uzivatele():
    from bot.utils.webserver import classify_callback_failure

    _, telo, status = classify_callback_failure(Exception("INVALID_TICKET: nope"))
    assert status == 502
    assert "není u tebe" in telo


def test_neznama_chyba_je_500_a_neobvinuje_uzivatele():
    from bot.utils.webserver import classify_callback_failure

    _, telo, status = classify_callback_failure(RuntimeError("pool is closed"))
    assert status == 500
    assert "není u tebe" in telo


def test_zadna_stranka_netvrdi_ze_je_spatne_heslo():
    """Regression for a specific lie.

    The old page offered "Your VSB account credentials are invalid" as a cause.
    That can never happen - a wrong password is handled by CAS on its side and it
    would not issue a ticket at all. We were sending people to check a correct
    password.
    """
    from bot.utils.webserver import classify_callback_failure

    for exc in (
        ValueError("Ticket already used"),
        ValueError("Invalid state parameter"),
        Exception("INVALID_TICKET"),
        RuntimeError("cokoli"),
    ):
        _, telo, _ = classify_callback_failure(exc)
        assert "credentials are invalid" not in telo
        assert "heslo" not in telo.lower() or "heslo máš správně" in telo.lower()


def test_kod_pro_moderatory_jde_oznacit_jednim_kliknutim():
    from bot.utils.webserver import _failure_reference_block

    blok = _failure_reference_block("VSB-ABC123")
    assert "VSB-ABC123" in blok
    # `user-select: all` is the difference between "I copy it" and "I retype it with a typo".
    assert "user-select:all" in blok


def test_kod_je_citelny_i_prepsany_z_mobilu():
    """No characters that can be confused: 0/O, 1/I/l."""
    from bot.services.auth_service import failure_ref

    for _ in range(200):
        kod = failure_ref()
        assert kod.startswith("VSB-")
        assert not set(kod[4:]) & set("01OIl")
