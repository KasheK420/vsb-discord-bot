"""
bot/utils/webserver.py
CAS callback web server for VSB Discord Bot.

Hardened for public exposure (Cloudflare). Routine traffic — root hits,
malformed requests, scanner probes, missing-param 4xx — is NEVER posted to
Discord; it only goes to the file logger at debug/info level. Discord embeds
(via auth_service.embed_logger) are reserved for:

  * successful CAS verification (handled inside auth_service — not here), and
  * NOTABLE security events: a single rate-limit/abuse alert per IP (with
    cooldown) and one daily traffic summary.

Pure, side-effect-free helpers (build_security_headers, register_hit /
WebserverStats math, format_daily_summary, valid_callback_params) are unit
tested in tests/test_webserver.py.
"""

import asyncio
import contextlib
import hmac
import html
import ipaddress
import logging
import os
import time
from collections import defaultdict
from datetime import UTC, datetime

from aiohttp import web

from ..database.database_service import database_service
from ..database.queries.ip_ban_queries import IPBanQueries
from ..services.ip_ban_service import get_ip_ban_service
from ..services.logging_service import LogLevel
from .nudge import normalize_target, nudge

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Config / tunables
#
# Read directly from the environment with safe defaults; they are not part of
# bot/utils/config.py because only this module uses them.
# --------------------------------------------------------------------------- #
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


# Requests from a single IP within ABUSE_WINDOW_S that meet/exceed this count
# trigger ONE Discord abuse alert (then cooldown).
WEBSERVER_ABUSE_THRESHOLD = _env_int("WEBSERVER_ABUSE_THRESHOLD", 60)
WEBSERVER_ABUSE_WINDOW_S = _env_int("WEBSERVER_ABUSE_WINDOW_S", 60)
# Minimum seconds between abuse alerts for the same IP (anti-spam cooldown).
WEBSERVER_ALERT_COOLDOWN_S = _env_int("WEBSERVER_ALERT_COOLDOWN_S", 600)
# Reject request bodies larger than this many bytes (defensive; GET has none).
WEBSERVER_MAX_BODY_BYTES = _env_int("WEBSERVER_MAX_BODY_BYTES", 16 * 1024)
# Daily summary loop interval (seconds). 24h by default.
WEBSERVER_SUMMARY_INTERVAL_S = _env_int("WEBSERVER_SUMMARY_INTERVAL_S", 24 * 60 * 60)


# --------------------------------------------------------------------------- #
# Pure helpers (no Discord / no I/O) — unit tested
# --------------------------------------------------------------------------- #
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    # Success/error pages use only inline <style> (no scripts, images, fonts);
    # lock everything else down.
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; img-src data:;"),
}


def build_security_headers(extra: dict | None = None) -> dict:
    """Return a fresh dict of baseline security headers, merged with *extra*.

    Pure: returns a new dict every call; *extra* wins on key collisions.
    """
    headers = dict(SECURITY_HEADERS)
    if extra:
        headers.update(extra)
    return headers


def resolve_client_ip(remote: str | None, headers) -> str | None:
    """Resolve the client IP for abuse accounting. Pure.

    Forwarded headers (CF-Connecting-IP, then first X-Forwarded-For hop) are
    only trusted when the direct socket peer is a private/docker address —
    i.e. our reverse proxy (NPM/Cloudflared). A public peer connecting
    directly can trivially spoof these headers to dodge rate accounting or
    frame another IP, so for public peers the socket address wins.
    """
    try:
        remote_is_private = remote is not None and ipaddress.ip_address(remote).is_private
    except ValueError:
        remote_is_private = False
    if remote_is_private:
        fwd = headers.get("CF-Connecting-IP") or headers.get("X-Forwarded-For")
        if fwd:
            return fwd.split(",")[0].strip()
    return remote


# Robots that fetch any URL they come across on their own. The callback is
# single-use, so a robot that loads it before the human steals their
# verification. The list is deliberately broad and matched as substrings — a
# false-positive robot loses at most a neutral 200, a false-negative human loses
# their verification.
_BOT_UA_MARKERS = (
    "google-read-aloud",
    "googlebot",
    "bingbot",
    "yandexbot",
    "duckduckbot",
    "baiduspider",
    "applebot",
    "discordbot",
    "twitterbot",
    "facebookexternalhit",
    "slackbot",
    "telegrambot",
    "whatsapp",
    "linkedinbot",
    "petalbot",
    "ahrefsbot",
    "semrushbot",
    "python-urllib",
    "python-requests",
    "curl/",
    "wget/",
    "headlesschrome",
    "bot;",
    "crawler",
    "spider",
    "preview",
)


def is_bot_user_agent(user_agent: str | None) -> bool:
    """Is this a robot whose callback must not be processed? Pure function."""
    if not user_agent:
        # A browser always identifies itself. An empty User-Agent on the
        # callback is a script or a scanner, not a student.
        return True
    ua = user_agent.lower()
    return any(marker in ua for marker in _BOT_UA_MARKERS)


def _failure_reference_block(ref: str, ticket_url: str | None = None) -> str:
    """A block with the error code that can be selected and copied.

    Purpose: someone whose verification failed for a reason on our side has
    nothing to fix themselves. They need just one thing — something to send to
    the moderators so they can find it. The code is also in the automatically
    created ticket, so the admin does not have to look anything up.

    `user-select: all` means a single click selects the whole code; on mobile
    that is the difference between "I copy it" and "I retype it with a typo".
    """
    odkaz = ""
    if ticket_url:
        odkaz = (
            f'<br><a href="{html.escape(ticket_url)}" '
            'style="color:#5865F2;font-weight:600">Otevřít vlákno na Discordu</a>'
        )
    return (
        '<div style="margin-top:1.5rem;padding:1rem;background:#f8f9fa;'
        'border-radius:10px;border:1px solid #e3e6ea">'
        '<div style="font-size:.85rem;color:#666;margin-bottom:.4rem">'
        "Kód pro moderátory / Reference code</div>"
        f'<code style="font-size:1.4rem;font-weight:700;letter-spacing:.05em;'
        f'user-select:all;-webkit-user-select:all;color:#2c3e50">{html.escape(ref)}</code>'
        '<div style="font-size:.85rem;color:#666;margin-top:.6rem">'
        "Pošli tenhle kód moderátorům — vlákno už jim založil bot, takže hned "
        "uvidí, co se stalo.<br>"
        "<em>Send this code to the moderators; a thread with the details is "
        "already waiting for them.</em>"
        f"{odkaz}</div></div>"
    )


def classify_callback_failure(exc: BaseException) -> tuple[str, str, int]:
    """Pick the heading, text and HTTP status based on the exception. Pure function.

    The goal is for the person to tell **whether the fault is theirs, the
    school's, or ours** and what to do next. That is the only question they care
    about at that moment.
    """
    zprava = str(exc)

    if "already used" in zprava:
        return (
            "Tenhle odkaz už byl použitý",
            "Každý ověřovací odkaz jde použít jen jednou. "
            "<strong>Pokud ses právě ověřil, je všechno v pořádku</strong> — "
            "zkontroluj si role na Discordu. Když roli nemáš, vrať se do Discordu "
            "a zmáčkni <strong>Ověřit se</strong> znovu.<br><br>"
            "<em>This link was already used. If you just verified, everything is "
            "fine — check your roles on Discord.</em>",
            400,
        )

    if "Invalid state" in zprava:
        return (
            "Odkaz už neplatí",
            "Ověřovací odkaz platí <strong>15 minut</strong> a tenhle už vypršel. "
            "Nic se nepokazilo, jen se to musí rozjet znovu.<br><br>"
            "Vrať se do Discordu, zmáčkni <strong>Ověřit se</strong> a použij "
            "nový odkaz.<br><br>"
            "<em>This link expired — they are valid for 15 minutes. Go back to "
            "Discord, press Ověřit se / Verify and use the fresh link.</em>",
            400,
        )

    # Errors returned by VŠB CAS itself (`raise Exception(f"{code}: {msg}")`).
    if any(k in zprava for k in ("INVALID_TICKET", "INVALID_SERVICE", "INVALID_REQUEST")):
        return (
            "VŠB SSO nepotvrdilo přihlášení",
            "Přihlásil ses, ale škola nám nepotvrdila tvoji identitu. "
            "<strong>Chyba není u tebe</strong> a heslo máš správně.<br><br>"
            "Zkus to za pár minut znovu z Discordu. Když to nepůjde ani "
            "napodruhé, napiš moderátorům — může být výpadek na "
            "<code>sso.vsb.cz</code>.<br><br>"
            "<em>VŠB SSO did not confirm your identity. This is not your fault. "
            "Try again in a few minutes.</em>",
            502,
        )

    return (
        "Něco se pokazilo na naší straně",
        "<strong>Chyba není u tebe</strong> a tvoje přihlášení na VŠB je "
        "v pořádku. Máme o problému záznam.<br><br>"
        "Zkus to prosím za pár minut znovu z Discordu; kdyby to trvalo, "
        "napiš moderátorům.<br><br>"
        "<em>Something broke on our side — not your fault. Your VŠB login is "
        "fine. Please try again in a few minutes.</em>",
        500,
    )


def valid_callback_params(ticket, state) -> bool:
    """True only when both CAS callback params are present, string, non-blank.

    Anything else is a malformed / scanner / spoofed callback and must result
    in a quiet 400 (debug log only, no Discord embed).
    """
    if not isinstance(ticket, str) or not ticket.strip():
        return False
    return not (not isinstance(state, str) or not state.strip())


class WebserverStats:
    """In-memory, per-process traffic counters.

    Tracks daily totals plus a sliding per-IP request log used for abuse
    detection. All math here is pure/deterministic given an injected clock,
    so it is unit-testable without a running event loop.
    """

    def __init__(
        self,
        abuse_threshold=WEBSERVER_ABUSE_THRESHOLD,
        abuse_window_s=WEBSERVER_ABUSE_WINDOW_S,
        alert_cooldown_s=WEBSERVER_ALERT_COOLDOWN_S,
    ):
        self.abuse_threshold = abuse_threshold
        self.abuse_window_s = abuse_window_s
        self.alert_cooldown_s = alert_cooldown_s
        # IP -> list[float] recent request timestamps (trimmed to window)
        self._recent: dict[str, list[float]] = defaultdict(list)
        # IP -> float last alert epoch (cooldown bookkeeping)
        self._last_alert: dict[str, float] = {}
        self.reset_daily()

    def reset_daily(self):
        self._prune_idle_ips()
        self.total_hits = 0
        self.unique_ips: set[str] = set()
        self.count_4xx = 0
        self.callback_success = 0
        self.callback_fail = 0
        self.window_started = time.time()

    def _prune_idle_ips(self, now: float | None = None) -> None:
        """Forget IPs whose window and alert cooldown have both lapsed.

        Without this the per-IP dicts only ever grow, so a scan from many
        addresses would leak memory for the lifetime of the process.
        """
        now = time.time() if now is None else now
        window_cutoff = now - self.abuse_window_s
        for ip in [
            ip for ip, bucket in self._recent.items() if not bucket or bucket[-1] < window_cutoff
        ]:
            del self._recent[ip]
        cooldown_cutoff = now - self.alert_cooldown_s
        for ip in [ip for ip, ts in self._last_alert.items() if ts < cooldown_cutoff]:
            del self._last_alert[ip]

    def record(self, ip: str | None, *, status: int, now: float | None = None) -> bool:
        """Record one request. Returns True iff this hit crosses the abuse
        threshold for *ip* and is NOT within an active alert cooldown (i.e. the
        caller should emit exactly one Discord alert)."""
        now = time.time() if now is None else now
        self.total_hits += 1
        if 400 <= status < 500:
            self.count_4xx += 1
        if not ip:
            return False
        self.unique_ips.add(ip)

        bucket = self._recent[ip]
        bucket.append(now)
        cutoff = now - self.abuse_window_s
        # trim old timestamps
        while bucket and bucket[0] < cutoff:
            bucket.pop(0)

        if len(bucket) < self.abuse_threshold:
            return False
        # threshold reached — respect cooldown. Default -inf so the very first
        # alert for an IP is never suppressed (0.0 would falsely look recent).
        last = self._last_alert.get(ip, float("-inf"))
        if now - last < self.alert_cooldown_s:
            return False
        self._last_alert[ip] = now
        return True

    def record_callback(self, success: bool):
        if success:
            self.callback_success += 1
        else:
            self.callback_fail += 1

    def snapshot(self) -> dict:
        return {
            "total_hits": self.total_hits,
            "unique_ips": len(self.unique_ips),
            "count_4xx": self.count_4xx,
            "callback_success": self.callback_success,
            "callback_fail": self.callback_fail,
        }


def format_daily_summary(stats: dict) -> dict:
    """Build the field map for the 24h summary embed. Pure."""
    return {
        "Total hits": str(stats.get("total_hits", 0)),
        "Unique IPs": str(stats.get("unique_ips", 0)),
        "4xx responses": str(stats.get("count_4xx", 0)),
        "CAS success": str(stats.get("callback_success", 0)),
        "CAS failed": str(stats.get("callback_fail", 0)),
    }


def format_abuse_alert(ip: str, hits: int, window_s: int) -> dict:
    """Build the field map for the abuse alert embed. Pure."""
    return {
        "Client IP": ip or "unknown",
        "Requests": f"{hits} in {window_s}s",
        "Action": "Rate-limit triggered",
        "Timestamp": datetime.now(UTC).strftime("%H:%M:%S UTC"),
    }


# --------------------------------------------------------------------------- #
# Internal endpoints (`/internal/*`)
#
# THIS SERVER IS PUBLIC. It answers on https://sso.vsb-discord.cz through
# Cloudflare -> NPM -> container:80 (verified 2026-07-28: GET / returns 200 with
# a CF-RAY header). Anything under /internal/ is therefore hostile territory by
# default and must survive being probed from the open internet.
#
# Three independent gates, all of which must pass:
#
#   1. NOT REGISTERED without a token. With BOT_INTERNAL_TOKEN unset the route
#      does not exist at all, so a deployment that forgot the secret exposes
#      nothing — it just loses the latency optimisation.
#   2. NOT PROXIED. Every hop in front of this server stamps the request:
#      Cloudflare adds CF-Connecting-IP/CF-Ray, NPM adds X-Forwarded-For and
#      X-Real-IP. A sibling container on the docker network adds none of them.
#      Any such header therefore means "this came from outside" and the answer
#      is 404. The socket peer must additionally be a private address.
#   3. BEARER TOKEN, compared with hmac.compare_digest.
#
# Failures are 404, not 401/403: an outsider must not even learn that the
# endpoint exists. The nudge carries no data, so the worst a leaked token could
# do is make a loop run early — but the gates above are what keep the actual
# control channel (the bot_actions queue, which lives in the database and is
# only writable by the web's DB user) out of reach.
# --------------------------------------------------------------------------- #
INTERNAL_PREFIX = "/internal/"

# Headers that only a reverse proxy / CDN adds. Presence of ANY of them proves
# the request did not come straight off the docker network.
PROXY_FINGERPRINT_HEADERS = (
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "X-Forwarded-Scheme",
    "X-Forwarded-Port",
    "X-Real-IP",
    "X-Original-URL",
    "Forwarded",
    "Via",
    "CF-Connecting-IP",
    "CF-Ray",
    "CF-IPCountry",
    "CF-Worker",
    "True-Client-IP",
)


def internal_token() -> str | None:
    """The shared secret, or None when the operator did not configure one."""
    token = (os.getenv("BOT_INTERNAL_TOKEN") or "").strip()
    return token or None


def looks_proxied(headers) -> bool:
    """True when the request carries a reverse-proxy / CDN fingerprint. Pure."""
    for name in PROXY_FINGERPRINT_HEADERS:
        try:
            value = headers.get(name)
        except Exception:  # pragma: no cover - exotic mapping
            return True
        if value:
            return True
    return False


def is_internal_peer(remote: str | None) -> bool:
    """True only for a private/loopback socket peer (i.e. a docker sibling)."""
    if not remote:
        return False
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback)


def authorize_internal(auth_header: str | None, token: str | None) -> bool:
    """
    ``Authorization: Bearer <token>`` against the configured secret. Pure.

    Constant-time comparison, and a missing token on either side is always a
    refusal — never an accidental "no token configured means everyone passes".
    """
    if not token or not isinstance(auth_header, str):
        return False
    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    return hmac.compare_digest(parts[1].strip(), token)


def parse_nudge_body(data) -> str | None:
    """``{"co": "actions"|"panels"|"config"}`` -> target name, or None. Pure."""
    if not isinstance(data, dict):
        return None
    return normalize_target(data.get("co"))


# --------------------------------------------------------------------------- #
# Web server
# --------------------------------------------------------------------------- #
class OAuthWebServer:
    def __init__(self, auth_service, host="0.0.0.0", port=80):
        self.auth_service = auth_service
        self.host = host
        self.port = port
        # client_max_size caps request bodies; oversized -> aiohttp 413.
        self.app = web.Application(client_max_size=WEBSERVER_MAX_BODY_BYTES)
        self.app.middlewares.append(self._security_middleware)
        self.request_count = 0
        self.stats = WebserverStats()
        # Strong refs for fire-and-forget tasks — see _spawn().
        self._bg_tasks: set[asyncio.Task] = set()
        self._runner: web.AppRunner | None = None
        self._summary_task: asyncio.Task | None = None
        # Read once at construction: rotating the secret means restarting the
        # container anyway (the web needs the new value too).
        self.internal_token = internal_token()
        self.nudges_accepted = 0
        self.nudges_rejected = 0
        self.setup_routes()

    def setup_routes(self):
        """Setup web server routes"""
        self.app.router.add_get("/", self.handle_root)
        self.app.router.add_get("/callback", self.handle_callback)
        self.app.router.add_get("/health", self.handle_health)
        # No token -> no route. See the INTERNAL_PREFIX block above.
        if self.internal_token:
            self.app.router.add_post("/internal/nudge", self.handle_internal_nudge)
            logger.info("Internal endpoint POST /internal/nudge registered (docker network only)")
        else:
            logger.info("BOT_INTERNAL_TOKEN not set - /internal/nudge NOT registered")

    # ----------------------------------------------------------------- #
    # Middleware: security headers on every response + uniform error swallow
    # ----------------------------------------------------------------- #
    @web.middleware
    async def _security_middleware(self, request: web.Request, handler):
        # Internal paths are cut off before routing, so a future /internal/*
        # route inherits the guard instead of having to remember it. A request
        # that reached us through the proxy is answered like a 404 for a path
        # that does not exist — same body, same headers, no hint.
        if request.path.startswith(INTERNAL_PREFIX) and not self._internal_request_allowed(request):
            return web.Response(
                status=404,
                text="",
                headers=build_security_headers({"Content-Type": "text/plain"}),
            )

        # Banlist first: a banned client must never reach a handler, and the
        # check is a set lookup in memory, so it costs less than the routing
        # it replaces. /health is exempt so a ban can never take monitoring down.
        if request.path != "/health":
            banned = self._banned_ip(request)
            if banned:
                return web.Response(
                    status=403,
                    text="Forbidden",
                    headers=build_security_headers({"Content-Type": "text/plain"}),
                )

        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            # aiohttp's own 4xx/413/malformed handling. Neutralize the body so
            # we never leak internals, count it, and never post to Discord.
            self._note_request(request, exc.status)
            neutral = web.Response(
                status=exc.status,
                text="" if exc.status == 404 else "Bad Request",
                headers=build_security_headers({"Content-Type": "text/plain"}),
            )
            return neutral
        except Exception as exc:  # unexpected — file log only, neutral 500
            logger.debug("Unhandled webserver error: %s", exc)
            self._note_request(request, 500)
            return web.Response(
                status=500,
                text="Internal Server Error",
                headers=build_security_headers({"Content-Type": "text/plain"}),
            )
        for k, v in build_security_headers().items():
            resp.headers.setdefault(k, v)
        return resp

    def _client_ip(self, request: web.Request) -> str | None:
        # Behind Cloudflare/NPM: forwarded headers are only trusted when the
        # socket peer is the (private) reverse proxy — see resolve_client_ip.
        # (Informational only — never trusted for auth.)
        return resolve_client_ip(request.remote, request.headers)

    def _spawn(self, coro) -> None:
        """
        Fire-and-forget a coroutine while keeping a strong reference.

        asyncio only holds a weak reference to a running task, so a bare
        create_task() can be garbage-collected mid-flight and the work silently
        never happens. Holding it until the done callback fires prevents that.
        """
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _banned_ip(self, request: web.Request) -> str | None:
        """The client's IP if it is on the banlist, else None."""
        service = get_ip_ban_service()
        if service is None:
            return None
        ip = self._client_ip(request)
        if ip and service.is_banned(ip):
            # Counting is best effort — never block the 403 on a DB write.
            self._spawn(IPBanQueries.bump_blocked(database_service.pool, ip))
            return ip
        return None

    def _note_request(self, request: web.Request, status: int) -> None:
        """Record a hit and fire a one-shot abuse alert if threshold crossed."""
        self.request_count += 1
        ip = self._client_ip(request)
        should_alert = self.stats.record(ip, status=status)
        if should_alert:
            # schedule (don't await inside sync helper) — best effort.
            self._spawn(self._emit_abuse_alert(ip))
            # Same signal, second consumer: turn the alert into an actual ban.
            service = get_ip_ban_service()
            if service is not None:
                self._spawn(
                    service.on_abuse_detected(
                        ip, self.stats.abuse_threshold, self.stats.abuse_window_s
                    )
                )

    async def _emit_abuse_alert(self, ip: str | None) -> None:
        logger.warning("Webserver abuse threshold crossed for IP=%s", ip)
        embed_logger = getattr(self.auth_service, "embed_logger", None)
        if not embed_logger:
            return
        try:
            await embed_logger.log_security_event(
                event_type="Webserver Abuse",
                description="A single client IP exceeded the request rate "
                "threshold on the public web server.",
                severity="high",
                details=format_abuse_alert(
                    ip, self.stats.abuse_threshold, self.stats.abuse_window_s
                ),
            )
        except Exception as exc:  # never let logging break the server
            logger.debug("Failed to emit abuse alert: %s", exc)

    # ----------------------------------------------------------------- #
    # Handlers
    # ----------------------------------------------------------------- #
    async def handle_root(self, request: web.Request) -> web.Response:
        """Root endpoint — always a neutral 200, never starts verification.

        There used to be a branch here that took `?_=<discord_id>` from the query
        string and generated a CAS login URL for that ID right away. That was a
        **bypass of the whole verification**: the endpoint is public on
        `sso.vsb-discord.cz` and nobody verified that ID. Anyone could send the link

            https://sso.vsb-discord.cz/?_=<someone else's discord id>

        to any VŠB student. They saw only the legitimate `sso.vsb.cz`, logged in
        with their real credentials — and the bot assigned their identity and the
        student role **to the Discord account chosen by the attacker**. Combined
        with `ON CONFLICT (login) DO UPDATE` in `verify_user`, this could even
        overwrite the verification record of an already verified person.

        Only `handle_auth_button` may start verification, where `discord_id`
        comes from a cryptographically signed Discord interaction
        (`interaction.user.id`) and cannot be forged. From there the user gets a
        ready-made link straight to CAS — this endpoint never took part in that
        flow and was not generated anywhere in the repo; it was dead code with a
        hole.
        """
        self._note_request(request, 200)
        logger.debug(
            "Root probe from %s ua=%s",
            self._client_ip(request),
            request.headers.get("User-Agent", "")[:80],
        )
        return web.Response(
            text="OK",
            status=200,
            headers=build_security_headers({"Content-Type": "text/plain"}),
        )

    async def handle_callback(self, request: web.Request) -> web.Response:
        """Handle CAS callback. Auth flow preserved; routine 4xx stay silent."""
        ticket = request.query.get("ticket")
        # State is returned to us inside the service URL; do NOT enforce a prefix.
        state = request.query.get("state", request.query.get("_"))
        client_ip = self._client_ip(request)

        if not valid_callback_params(ticket, state):
            # Malformed / scanner / spoofed callback — quiet 400, NO Discord.
            self._note_request(request, 400)
            logger.debug(
                "Invalid callback from %s (has_ticket=%s has_state=%s)",
                client_ip,
                bool(ticket),
                bool(state),
            )
            return web.Response(
                text="Bad Request",
                status=400,
                headers=build_security_headers({"Content-Type": "text/plain"}),
            )

        # Robots must not consume the verification. The callback is single-use:
        # whoever loads it first burns the CAS ticket. Measured 2026-08-02: Google
        # Read Aloud (the Android service that reads pages aloud) fetches the URL
        # a few seconds after the user — 87 requests, one of which **got through
        # first** and consumed the ticket. That person was verified, but their
        # browser showed "Authentication Failed". The other 86 raised a red alarm
        # in the admin log for what was just working replay protection.
        #
        # So robots get a neutral 200 and the callback is not processed at all.
        ua = request.headers.get("User-Agent", "")
        if is_bot_user_agent(ua):
            self._note_request(request, 200)
            logger.debug("Callback od robota (%s) ignorován", ua[:60])
            return web.Response(
                text="OK",
                status=200,
                headers=build_security_headers({"Content-Type": "text/plain"}),
            )

        # Process the authentication (auth_service handles success embeds itself).
        try:
            result = await self.auth_service.process_cas_callback(
                ticket,
                state,
                client_ip=client_ip,
                request_headers=dict(request.headers),
            )
            user_info = (result or {}).get("user_info", {}) or {}
            rendered_user = {
                "display_name": user_info.get("cn") or user_info.get("uid") or "User",
                "login": user_info.get("uid", "unknown"),
                "linked_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
            }
            self._note_request(request, 200)
            self.stats.record_callback(True)
            html_content = self.generate_success_page(rendered_user)
            return web.Response(
                text=html_content,
                status=200,
                headers=build_security_headers({"Content-Type": "text/html; charset=utf-8"}),
            )
        except Exception as e:
            # Distinguish the cause. EVERYTHING used to end up on a single English
            # page with HTTP 500 and the sentence "Authentication could not be
            # completed" — from which nobody could tell whether the fault was
            # theirs, the school's, or ours. One of the suggested causes ("your
            # VSB credentials are invalid") could never happen anyway: CAS handles
            # a wrong password on its side and would not issue a ticket at all.
            # We were sending people to check a password that was correct.
            #
            # The HTTP status matters too: 500 means "our fault" and risks
            # Cloudflare substituting its own error page for this one.
            nadpis, telo, status = classify_callback_failure(e)
            ref = getattr(e, "ref", None)
            ticket_url = getattr(e, "ticket_url", None)
            if ref:
                telo += _failure_reference_block(ref, ticket_url)
            logger.info("CAS callback selhal (%s): %s", status, e)
            self._note_request(request, status)
            self.stats.record_callback(False)
            html_content = self.generate_error_page("", title=nadpis, body_html=telo)
            return web.Response(
                text=html_content,
                status=status,
                headers=build_security_headers({"Content-Type": "text/html; charset=utf-8"}),
            )

    def _internal_request_allowed(self, request: web.Request) -> bool:
        """
        True only for a request that came straight off the docker network.

        Deliberately ignores the token here — this gate is about WHERE the
        request entered from, and it runs before routing so it also covers
        paths that do not exist. The token is checked in the handler.
        """
        if not self.internal_token:
            return False
        if looks_proxied(request.headers):
            logger.debug("Internal path %s refused: proxy headers present", request.path)
            return False
        if not is_internal_peer(request.remote):
            logger.debug(
                "Internal path %s refused: peer %s is not private", request.path, request.remote
            )
            return False
        return True

    async def handle_internal_nudge(self, request: web.Request) -> web.Response:
        """
        Wake one of the bot's polling loops (contract: "Šťouch", i.e. a nudge).

        Carries no data and changes nothing: the queue in the database stays the
        only source of truth, so a lost, duplicated or refused nudge costs at
        most one poll interval. That is what lets the web fire it with a 1 s
        timeout and ignore the outcome.
        """
        if not authorize_internal(request.headers.get("Authorization"), self.internal_token):
            self.nudges_rejected += 1
            logger.warning("Internal nudge refused: bad or missing bearer token")
            return web.Response(
                status=404,
                text="",
                headers=build_security_headers({"Content-Type": "text/plain"}),
            )
        try:
            data = await request.json()
        except Exception:
            data = None
        target = parse_nudge_body(data)
        if target is None:
            self.nudges_rejected += 1
            return web.json_response(
                {"ok": False, "error": 'očekávám {"co": "actions"|"panels"|"config"}'},
                status=400,
                headers=build_security_headers(),
            )
        nudge(target)
        self.nudges_accepted += 1
        logger.debug("Internal nudge accepted for %s", target)
        return web.json_response({"ok": True}, status=202, headers=build_security_headers())

    async def handle_health(self, request: web.Request) -> web.Response:
        """Lightweight health check — always 200, never logged to Discord."""
        # Count but keep it cheap; health probes are the noisiest routine hit.
        # Record in stats so /health traffic shows in the daily summary and
        # abuse accounting, but deliberately ignore the alert signal: health
        # probes must never produce Discord embeds.
        self.request_count += 1
        self.stats.record(self._client_ip(request), status=200)
        return web.json_response(
            {"status": "ok"},
            headers=build_security_headers(),
        )

    # ----------------------------------------------------------------- #
    # Lifecycle
    # ----------------------------------------------------------------- #
    async def start(self):
        """Start the web server + daily summary loop."""
        try:
            self._runner = web.AppRunner(self.app)
            await self._runner.setup()
            site = web.TCPSite(self._runner, self.host, self.port)
            await site.start()
            logger.info(f"OAuth web server started on {self.host}:{self.port}")

            # Start daily summary loop (graceful; failures never crash startup).
            if WEBSERVER_SUMMARY_INTERVAL_S > 0:
                self._summary_task = asyncio.create_task(self._summary_loop())
        except Exception as e:
            logger.error(f"Failed to start web server: {e}")
            raise

    async def _summary_loop(self):
        """Emit one Discord summary embed every WEBSERVER_SUMMARY_INTERVAL_S
        and reset the daily counters. Cancelled cleanly on stop()."""
        try:
            while True:
                await asyncio.sleep(WEBSERVER_SUMMARY_INTERVAL_S)
                await self._emit_daily_summary()
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # never let the loop die noisily
            logger.debug("Summary loop error: %s", exc)

    async def _emit_daily_summary(self):
        snap = self.stats.snapshot()
        self.stats.reset_daily()
        logger.info("Webserver 24h summary: %s", snap)
        embed_logger = getattr(self.auth_service, "embed_logger", None)
        if not embed_logger:
            return
        try:
            await embed_logger.log_custom(
                service="Web Server",
                title="Daily Traffic Summary",
                description="Public web server activity over the last 24h.",
                level=LogLevel.INFO,
                fields=format_daily_summary(snap),
                footer="Webserver • 24h summary",
            )
        except Exception as exc:
            logger.debug("Failed to emit daily summary: %s", exc)

    async def stop(self):
        """Stop the web server (no Discord embed — routine lifecycle)."""
        if self._summary_task:
            self._summary_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._summary_task
            self._summary_task = None
        if self._runner:
            try:
                await self._runner.cleanup()
            except Exception as exc:
                logger.debug("Runner cleanup error: %s", exc)
        logger.info(f"OAuth web server on {self.host}:{self.port} shutting down")

    # ----------------------------------------------------------------- #
    # HTML pages
    # ----------------------------------------------------------------- #
    def generate_success_page(self, user_info: dict) -> str:
        """Generate beautiful success page"""
        # CAS-derived values are attacker-influenced — escape everything that
        # is interpolated into the HTML to prevent XSS.
        display_name = html.escape(str(user_info.get("display_name", "Not provided")))
        login = html.escape(str(user_info.get("login", "Not provided")))
        linked_at = html.escape(str(user_info.get("linked_at", "Just now")))
        return f"""
<!DOCTYPE html>
<html lang="cs">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Hotovo — VŠB Discord</title>
    <style>
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}

        body {{
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            color: #333;
        }}

        .success-container {{
            background: white;
            padding: 3rem;
            border-radius: 20px;
            box-shadow: 0 20px 40px rgba(0,0,0,0.1);
            text-align: center;
            max-width: 500px;
            width: 90%;
        }}

        .success-icon {{
            width: 80px;
            height: 80px;
            background: #4CAF50;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            margin: 0 auto 2rem;
            font-size: 2.5rem;
        }}

        .success-title {{
            font-size: 2rem;
            color: #2c3e50;
            margin-bottom: 1rem;
            font-weight: 600;
        }}

        .success-message {{
            font-size: 1.1rem;
            color: #666;
            margin-bottom: 2rem;
            line-height: 1.6;
        }}

        .user-info {{
            background: #f8f9fa;
            padding: 1.5rem;
            border-radius: 12px;
            margin-bottom: 2rem;
        }}

        .user-detail {{
            margin-bottom: 0.5rem;
            font-size: 1rem;
        }}

        .user-detail strong {{
            color: #2c3e50;
        }}

        .close-instruction {{
            color: #666;
            font-style: italic;
            font-size: 0.9rem;
        }}

        .vsb-logo {{
            width: 100px;
            opacity: 0.7;
            margin-top: 2rem;
        }}
    </style>
</head>
<body>
    <div class="success-container">
        <div class="success-icon">
            ✅
        </div>

        <h1 class="success-title">Hotovo! 🎓</h1>

        <div class="success-message">
            Tvůj VŠB účet je propojený s Discordem a roli <strong>Student</strong> už máš.<br>
            Kdyby ti do minuty nenaskočila, napiš moderátorům — ověřovat se znovu nemusíš.<br><br>
            <em>Your VŠB account is linked and the Student role is assigned. If it does not
            show up within a minute, ping the moderators — no need to verify again.</em>
        </div>

        <div class="user-info">
            <div class="user-detail"><strong>Name:</strong> {display_name}</div>
            <div class="user-detail"><strong>Login:</strong> {login}</div>
            <div class="user-detail"><strong>Status:</strong> Verified ✅</div>
            <div class="user-detail"><strong>Linked:</strong> {linked_at}</div>
        </div>

        <p class="close-instruction">
            You can safely close this window and return to Discord.
        </p>

        <div class="vsb-logo">
            🎓 VSB-TUO
        </div>
    </div>
</body>
</html>
        """

    def generate_error_page(
        self,
        error_message: str,
        title: str = "Ověření se nepovedlo",
        *,
        body_html: str | None = None,
    ) -> str:
        """Error page.

        `error_message` is **always escaped** — that is the default, safe path.
        Custom formatting (links, bold) is passed exclusively via `body_html`,
        which is an explicit statement that "this HTML is mine, not from the
        user". `str(e)` must never go there.

        Split on purpose: if escaping disappeared from the default path,
        injection would only be a matter of who next calls this function with
        foreign text.
        """
        title = html.escape(str(title))
        error_message = body_html if body_html is not None else html.escape(str(error_message))
        return f"""
<!DOCTYPE html>
<html lang="cs">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Ověření — VŠB Discord</title>
    <style>
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}

        body {{
            font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            background: linear-gradient(135deg, #ff7b7b 0%, #f06292 100%);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            color: #333;
        }}

        .error-container {{
            background: white;
            padding: 3rem;
            border-radius: 20px;
            box-shadow: 0 20px 40px rgba(0,0,0,0.1);
            text-align: center;
            max-width: 500px;
            width: 90%;
        }}

        .error-icon {{
            width: 80px;
            height: 80px;
            background: #f44336;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            margin: 0 auto 2rem;
            font-size: 2.5rem;
        }}

        .error-title {{
            font-size: 2rem;
            color: #2c3e50;
            margin-bottom: 1rem;
            font-weight: 600;
        }}

        .error-message {{
            font-size: 1.1rem;
            color: #666;
            margin-bottom: 2rem;
            line-height: 1.6;
            background: #fff3cd;
            padding: 1rem;
            border-radius: 8px;
            border-left: 4px solid #ffc107;
        }}

        .help-text {{
            color: #666;
            font-size: 0.95rem;
            line-height: 1.5;
            margin-bottom: 2rem;
        }}

        .contact-info {{
            background: #f8f9fa;
            padding: 1.5rem;
            border-radius: 12px;
            margin-bottom: 1rem;
            font-size: 0.9rem;
        }}

        .retry-instruction {{
            color: #666;
            font-style: italic;
            font-size: 0.9rem;
        }}
    </style>
</head>
<body>
    <div class="error-container">
        <div class="error-icon">
            ❌
        </div>

        <h1 class="error-title">{title}</h1>

        <div class="error-message">
            {error_message}
        </div>

        <p class="retry-instruction">
            Tuhle stránku můžeš zavřít a vrátit se do Discordu.<br>
            <em>You can close this window and return to Discord.</em>
        </p>
    </div>
</body>
</html>
        """
