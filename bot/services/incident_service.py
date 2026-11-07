# bot/services/incident_service.py
#
# Automatic incidents from repeated errors.
#
# Motivation: `EmbedLogger.log_error` marks every error as CRITICAL, so
# "alert on critical" would mean alerting on anything. A single error is not
# interesting (it happens), but **the same error repeating** is. Only that is
# a broken thing someone should go and fix.
#
# An incident is therefore opened only when the same fingerprint (service +
# exception type + normalised message) exceeds an occurrence threshold within a
# time window. Then one alert goes out and a cooldown starts, so the alerts do not
# become the very spam they are meant to protect against.
#
# State lives in memory (occurrence window) and in the database (history for the
# web). A database outage means "history is not written", not a lost alert.
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field

import asyncpg

logger = logging.getLogger(__name__)

# How many occurrences within `WINDOW_S` open an incident.
DEFAULT_THRESHOLD = 5
# Window in which occurrences are counted.
DEFAULT_WINDOW_S = 600.0
# How long to stay silent about the same fingerprint after an alert.
DEFAULT_COOLDOWN_S = 3600.0
# How long to wait for a pool connection when writing an incident. See the comment
# in `IncidentQueries.touch`: this runs on every error, including when the
# database is the very thing that is broken.
ACQUIRE_TIMEOUT_S = 2.0

# Numbers, hex strings and UUIDs in messages are almost always the variable part
# (user ID, port, timestamp). Without blanking them out every occurrence would have
# a different fingerprint and the threshold would never be reached.
_DIGITS = re.compile(r"\d+")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)


def fingerprint(service: str, error_type: str, message: str) -> str:
    """Stable error fingerprint. Pure function.

    Deliberately **not** based on ``hash()``: in Python that is non-deterministic
    across processes (PYTHONHASHSEED), so the same error would get a different ID
    after every restart and could not be traced. Uses md5, truncated to 12 characters.
    """
    norm = _HEX.sub("<hex>", message or "")
    norm = _DIGITS.sub("<n>", norm)
    norm = " ".join(norm.split())[:300]
    raw = f"{service}|{error_type}|{norm}"
    return hashlib.md5(raw.encode("utf-8", "replace")).hexdigest()[:12]


@dataclass
class _Window:
    """Occurrences of one fingerprint over time + when it was last alerted on."""

    hits: list[float] = field(default_factory=list)
    last_alert: float = 0.0


class IncidentTracker:
    """Counts repeated errors and decides when it is time to wake someone up."""

    def __init__(
        self,
        *,
        threshold: int = DEFAULT_THRESHOLD,
        window_s: float = DEFAULT_WINDOW_S,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
    ) -> None:
        self.threshold = max(1, int(threshold))
        self.window_s = float(window_s)
        self.cooldown_s = float(cooldown_s)
        self._windows: dict[str, _Window] = {}

    def record(self, fp: str, *, now: float | None = None) -> bool:
        """Record an occurrence. Returns ``True`` when an incident should be opened.

        ``now`` is injectable for tests; otherwise a window test would have to
        actually wait.
        """
        ts = now if now is not None else time.time()
        win = self._windows.setdefault(fp, _Window())

        cutoff = ts - self.window_s
        win.hits = [h for h in win.hits if h >= cutoff]
        win.hits.append(ts)

        if len(win.hits) < self.threshold:
            return False
        if ts - win.last_alert < self.cooldown_s:
            return False

        win.last_alert = ts
        # The window is reset after an alert so the next incident needs the full
        # number of occurrences again, not just one more above the threshold.
        win.hits = []
        return True

    def prune(self, *, now: float | None = None) -> int:
        """Drop fingerprints nobody has heard of in a long time. Returns the count."""
        ts = now if now is not None else time.time()
        horizon = ts - max(self.window_s, self.cooldown_s) * 2
        dead = [
            fp
            for fp, w in self._windows.items()
            if (not w.hits or max(w.hits) < horizon) and w.last_alert < horizon
        ]
        for fp in dead:
            self._windows.pop(fp, None)
        return len(dead)


class IncidentQueries:
    """Incident history for the web."""

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_incidents (
                fingerprint TEXT PRIMARY KEY,
                service     TEXT        NOT NULL,
                error_type  TEXT        NOT NULL,
                message     TEXT        NOT NULL,
                context     TEXT,
                occurrences INTEGER     NOT NULL DEFAULT 1,
                alerts      INTEGER     NOT NULL DEFAULT 0,
                status      TEXT        NOT NULL DEFAULT 'open',
                first_seen  TIMESTAMPTZ NOT NULL DEFAULT now(),
                last_seen   TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS bot_incidents_open_idx "
                "ON bot_incidents (last_seen DESC) WHERE status = 'open';"
            )

    @staticmethod
    async def touch(
        pool: asyncpg.Pool | None,
        fp: str,
        *,
        service: str,
        error_type: str,
        message: str,
        context: str | None,
        alerted: bool,
    ) -> None:
        """Record an occurrence. Reopens an incident that came back after being closed."""
        if pool is None:
            return
        try:
            # The acquire timeout matters here. This runs on EVERY bot error,
            # and errors arrive in waves precisely when the database is
            # overloaded or the pool is exhausted. `acquire()` without a timeout waits
            # indefinitely, so diagnostics would hang at the very moment they are
            # meant to diagnose, and block the caller inside `log_error`.
            # An unwritten incident is an acceptable loss; a stuck bot is not.
            async with pool.acquire(timeout=ACQUIRE_TIMEOUT_S) as conn:
                await conn.execute(
                    """
                    INSERT INTO bot_incidents
                        (fingerprint, service, error_type, message, context,
                         occurrences, alerts, status)
                    VALUES ($1, $2, $3, $4, $5, 1, $6, 'open')
                    ON CONFLICT (fingerprint) DO UPDATE SET
                        occurrences = bot_incidents.occurrences + 1,
                        alerts      = bot_incidents.alerts + $6,
                        last_seen   = now(),
                        context     = COALESCE(EXCLUDED.context, bot_incidents.context),
                        status      = CASE
                            WHEN bot_incidents.status = 'closed' THEN 'open'
                            ELSE bot_incidents.status
                        END
                    """,
                    fp,
                    service[:200],
                    error_type[:200],
                    (message or "")[:2000],
                    (context or None) and str(context)[:2000],
                    1 if alerted else 0,
                )
        except Exception as e:
            logger.warning("Incident %s se nepodařilo zapsat: %s", fp, e)

    @staticmethod
    async def open_incidents(pool: asyncpg.Pool | None, limit: int = 20) -> list[dict]:
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM bot_incidents WHERE status = 'open' "
                "ORDER BY last_seen DESC LIMIT $1",
                int(limit),
            )
        return [dict(r) for r in rows]
