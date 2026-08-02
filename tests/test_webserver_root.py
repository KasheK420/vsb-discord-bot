"""
Root endpoint webserveru nesmí zahajovat ověření.

Dřív tu byla větev, která z query stringu vzala `?_=<discord_id>` a rovnou pro
to ID vygenerovala CAS login URL. Endpoint je veřejný na `sso.vsb-discord.cz`
a to ID nikdo neověřoval, takže šlo poslat studentovi VŠB odkaz

    https://sso.vsb-discord.cz/?_=<cizí discord id>

Student viděl jen legitimní `sso.vsb.cz`, přihlásil se svými skutečnými údaji
a bot přiřadil jeho identitu a studentskou roli **cizímu Discord účtu**.

Ověření smí zahájit jedině tlačítko v Discordu, kde `discord_id` pochází
z podepsané interakce.
"""

from __future__ import annotations

import inspect
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.webserver import OAuthWebServer  # noqa: E402


def _kod_bez_docstringu(fn) -> str:
    """Zdroj funkce bez docstringu.

    Docstring `handle_root` ten útok popisuje, takže by kontrola na řetězce
    našla sama sebe. Testovat se má kód, ne komentář o kódu.
    """
    zdroj = inspect.getsource(fn)
    doc = inspect.getdoc(fn)
    if doc:
        for radek in doc.splitlines():
            zdroj = zdroj.replace(radek, "")
    return zdroj


def test_root_nikdy_negeneruje_cas_url():
    """Regrese: v `handle_root` nesmí být volání, které zahajuje ověření."""
    zdroj = _kod_bez_docstringu(OAuthWebServer.handle_root)
    assert "generate_cas_login_url" not in zdroj, (
        "handle_root zahajuje CAS ověření — to je obejití autentizace, "
        "discord_id z query stringu nikdo neověřuje"
    )


def test_root_necte_discord_id_z_query():
    zdroj = _kod_bez_docstringu(OAuthWebServer.handle_root)
    assert 'request.query.get("_")' not in zdroj
    assert "discord_id" not in zdroj


def test_root_nepresmerovava():
    """302 z rootu znamenalo přesměrování na CAS — nic jiného tam nebylo."""
    zdroj = _kod_bez_docstringu(OAuthWebServer.handle_root)
    assert "302" not in zdroj


def test_cas_url_generuje_jen_overeny_tok():
    """Jediný, kdo smí ověření zahájit, je handler tlačítka z Discordu.

    Kontroluje se, že `discord_id` pochází z interakce, ne z HTTP requestu.
    """
    from bot.services.auth_service import AuthService

    zdroj = inspect.getsource(AuthService.handle_auth_button)
    assert "interaction.user.id" in zdroj
