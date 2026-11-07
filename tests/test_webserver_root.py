"""
The webserver root endpoint must not start verification.

There used to be a branch that took `?_=<discord_id>` from the query string and
generated a CAS login URL for that ID straight away. The endpoint is public on
`sso.vsb-discord.cz` and nobody verified the ID, so you could send a VŠB student
the link

    https://sso.vsb-discord.cz/?_=<someone else's discord id>

The student saw only the legitimate `sso.vsb.cz`, logged in with their real
credentials, and the bot assigned their identity and student role to **someone
else's Discord account**.

Verification may only be started by the button in Discord, where `discord_id`
comes from a signed interaction.
"""

from __future__ import annotations

import inspect
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from bot.utils.webserver import OAuthWebServer


def _kod_bez_docstringu(fn) -> str:
    """Function source without its docstring.

    The `handle_root` docstring describes the attack, so a string check would
    find itself. The code should be tested, not a comment about the code.
    """
    zdroj = inspect.getsource(fn)
    doc = inspect.getdoc(fn)
    if doc:
        for radek in doc.splitlines():
            zdroj = zdroj.replace(radek, "")
    return zdroj


def test_root_nikdy_negeneruje_cas_url():
    """Regression: `handle_root` must not contain a call that starts verification."""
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
    """A 302 from the root meant a redirect to CAS; there was nothing else there."""
    zdroj = _kod_bez_docstringu(OAuthWebServer.handle_root)
    assert "302" not in zdroj


def test_cas_url_generuje_jen_overeny_tok():
    """The only thing allowed to start verification is the Discord button handler.

    Checks that `discord_id` comes from the interaction, not from the HTTP request.
    """
    from bot.services.auth_service import AuthService

    zdroj = inspect.getsource(AuthService.handle_auth_button)
    assert "interaction.user.id" in zdroj
