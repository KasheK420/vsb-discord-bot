# bot/services/incident_service.py
#
# Automatické incidenty z opakovaných chyb.
#
# Motivace: `EmbedLogger.log_error` označuje každou chybu jako CRITICAL, takže
# „upozorni na critical“ by znamenalo upozornit na cokoli. Zajímavá není jedna
# chyba — ta se stane — ale **stejná chyba, která se opakuje**. Teprve to je
# rozbitá věc, kterou má někdo jít spravit.
#
# Incident se proto zakládá, až když stejný otisk (služba + typ výjimky +
# normalizovaná zpráva) překročí práh výskytů v časovém okně. Pak se jednou
# upozorní a nastoupí cooldown, aby se z upozornění nestal ten samý spam, před
# kterým má chránit.
#
# Stav je v paměti (okno výskytů) i v databázi (historie pro web). Výpadek
# databáze znamená „nezapíše se historie“, ne ztrátu upozornění.
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field

import asyncpg

logger = logging.getLogger(__name__)

# Kolik výskytů ve `WINDOW_S` založí incident.
DEFAULT_THRESHOLD = 5
# Okno, ve kterém se výskyty počítají.
DEFAULT_WINDOW_S = 600.0
# Jak dlouho po upozornění mlčet o stejném otisku.
DEFAULT_COOLDOWN_S = 3600.0
# Jak dlouho čekat na spojení z poolu při zápisu incidentu. Viz komentář
# v `IncidentQueries.touch` — tohle běží při každé chybě, tedy i tehdy, když je
# databáze zrovna to, co je rozbité.
ACQUIRE_TIMEOUT_S = 2.0

# Čísla, hexy a UUID ve zprávách jsou skoro vždy proměnlivá část (ID uživatele,
# port, timestamp). Bez jejich setření by každý výskyt měl jiný otisk a práh by
# se nikdy nepřekročil.
_DIGITS = re.compile(r"\d+")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)


def fingerprint(service: str, error_type: str, message: str) -> str:
    """Stabilní otisk chyby. Čistá funkce.

    Záměrně **není** postavená na ``hash()`` — ten je v Pythonu mezi procesy
    nedeterministický (PYTHONHASHSEED), takže by stejná chyba měla po každém
    restartu jiné ID a nešla by dohledat. Používá se md5, zkrácené na 12 znaků.
    """
    norm = _HEX.sub("<hex>", message or "")
    norm = _DIGITS.sub("<n>", norm)
    norm = " ".join(norm.split())[:300]
    raw = f"{service}|{error_type}|{norm}"
    return hashlib.md5(raw.encode("utf-8", "replace")).hexdigest()[:12]


@dataclass
class _Window:
    """Výskyty jednoho otisku v čase + kdy se o něm naposled upozornilo."""

    hits: list[float] = field(default_factory=list)
    last_alert: float = 0.0


class IncidentTracker:
    """Počítá opakování chyb a rozhoduje, kdy je čas někoho vzbudit."""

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
        """Zaznamená výskyt. Vrací ``True``, když se má založit incident.

        ``now`` je vstřikovatelný kvůli testům — jinak by test na okno musel
        reálně čekat.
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
        # Okno se po upozornění nuluje, aby další incident potřeboval znovu
        # plný počet výskytů, ne jen jeden nad prahem.
        win.hits = []
        return True

    def prune(self, *, now: float | None = None) -> int:
        """Zahodí otisky, o kterých už dlouho nikdo neslyšel. Vrací počet."""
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
    """Historie incidentů pro web."""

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
        """Zapíše výskyt. Znovuotevře incident, který se vrátil po uzavření."""
        if pool is None:
            return
        try:
            # Timeout na acquire je tu podstatný. Tohle běží při KAŽDÉ chybě
            # bota, a chyby přicházejí ve vlnách právě když je databáze
            # přetížená nebo je vyčerpaný pool. `acquire()` bez timeoutu čeká
            # neomezeně, takže by diagnostika visela v okamžiku, který má
            # diagnostikovat, a blokovala by volajícího uvnitř `log_error`.
            # Nezapsaný incident je přijatelná ztráta; zaseknutý bot ne.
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
