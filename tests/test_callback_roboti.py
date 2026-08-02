"""
Roboti nesmí uživateli sebrat ověření.

CAS callback je jednorázový — kdo ho načte první, spálí ticket. Naměřeno na
produkci 2026-08-02: **Google Read Aloud** (služba, která na Androidu předčítá
stránky) si adresu callbacku stáhne pár vteřin po uživateli.

    87 požadavků z Google-Read-Aloud
     └─ 86× odpověď 500 (ticket už byl použit)
     └─  1× odpověď 200  ← robot stihl být PRVNÍ a ticket spotřeboval

Ten jeden případ znamená, že se člověk ověřil, ale ve svém prohlížeči uviděl
„Authentication Failed". Zbylých 86 vyrobilo červený poplach v admin logu za
něco, co byla jen fungující ochrana proti replay — a naučilo tím adminy
červené hlášky přehlížet.
"""

from __future__ import annotations

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.webserver import is_bot_user_agent  # noqa: E402

# Skutečný User-Agent z produkčního logu, který ticket spotřeboval.
GOOGLE_READ_ALOUD = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/138.0.0.0 Mobile Safari/537.36 (compatible; Google-Read-Aloud; "
    "+https://support.google.com/webmasters/answer/1061943)"
)

# Skutečné prohlížeče — tyhle MUSÍ projít, jinak lidem sebereme ověření my.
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
    """Regrese na konkrétní případ z produkce."""
    assert is_bot_user_agent(GOOGLE_READ_ALOUD) is True


@pytest.mark.parametrize("ua", PROHLIZECE)
def test_skutecny_prohlizec_neni_robot(ua):
    """Falešně pozitivní detekce = uživatel se nemůže ověřit. To je horší
    než pustit robota, takže tenhle test je důležitější než ten nad ním."""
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
    """Prohlížeč se vždy představí. Prázdno u callbacku je skript."""
    assert is_bot_user_agent("") is True
    assert is_bot_user_agent(None) is True


def test_handler_roboty_odmita_pred_zpracovanim():
    """Kontrola musí být PŘED voláním auth service, ne až za ním.

    Kdyby byla za, robot by ticket stihl spotřebovat a kontrola by přišla
    pozdě — což je přesně ta chyba, kterou test hlídá.
    """
    import inspect

    from bot.utils.webserver import OAuthWebServer

    zdroj = inspect.getsource(OAuthWebServer.handle_callback)
    poz_kontroly = zdroj.find("is_bot_user_agent")
    poz_zpracovani = zdroj.find("process_cas_callback")
    assert poz_kontroly != -1, "handle_callback roboty vůbec nekontroluje"
    assert poz_zpracovani != -1
    assert poz_kontroly < poz_zpracovani, "kontrola robota je až za zpracováním callbacku"
