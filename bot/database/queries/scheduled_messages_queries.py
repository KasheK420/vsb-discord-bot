# bot/database/queries/scheduled_messages_queries.py
#
# Perzistence pro `scheduled_messages` — plánované a opakované zprávy
# (kontrakt docs/2026-07-28-db-kontrakt-web.md §7).
#
# Rozdělení vlastnictví (stejný vzorec jako `panel_publish_queue`):
#   * WEB píše ZADÁNÍ: name, channel_id, payload, schedule_kind, run_at,
#     cron_expr, interval_min, enabled, created_by — a při každé změně plánu
#     nuluje `next_run_at`, čímž řekne „přepočítej“;
#   * BOT píše VÝSLEDEK: next_run_at, last_run_at, run_count, last_error a
#     (jen u jednorázových a u neproveditelných plánů) `enabled = false`.
#
# Řádky se nemažou samy — smazat plánovanou zprávu smí jen člověk z webu.
# Každá metoda snese ``pool is None``, takže výpadek databáze znamená „nic se
# neodešle“, ne pád bota.
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import asyncpg

VALID_KINDS = ("once", "cron", "interval")


class ScheduledMessagesQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        """Vytvoří tabulku a indexy. Idempotentní, běží při startu bota."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_messages (
                id            BIGSERIAL PRIMARY KEY,
                created_at    timestamptz NOT NULL DEFAULT now(),
                updated_at    timestamptz NOT NULL DEFAULT now(),
                name          text NOT NULL,
                channel_id    BIGINT NOT NULL,
                payload       jsonb NOT NULL DEFAULT '{}',
                schedule_kind text NOT NULL DEFAULT 'once'
                              CHECK (schedule_kind IN ('once','cron','interval')),
                run_at        timestamptz,
                cron_expr     text,
                interval_min  int,
                enabled       boolean NOT NULL DEFAULT false,
                last_run_at   timestamptz,
                next_run_at   timestamptz,
                last_error    text,
                run_count     int NOT NULL DEFAULT 0,
                created_by    BIGINT
            );
            """)
            # Splatné řádky se hledají jen mezi zapnutými — částečný index je
            # přesně to, co tenhle dotaz potřebuje.
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS sched_msg_due_idx "
                "ON scheduled_messages (next_run_at) WHERE enabled;"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS sched_msg_updated_idx "
                "ON scheduled_messages (updated_at DESC);"
            )

    @staticmethod
    async def fetch_active(pool: asyncpg.Pool | None, *, limit: int = 200) -> list[dict[str, Any]]:
        """
        Zapnuté plány — buď splatné, nebo bez vypočítaného `next_run_at`.

        Druhá podmínka je způsob, jak web říká „změnil jsem plán“: nastaví
        `next_run_at = NULL` a bot ho při nejbližším průchodu dopočítá. Žádný
        další signál mezi webem a botem tak není potřeba.
        """
        if pool is None:
            return []
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM scheduled_messages
                 WHERE enabled
                   AND (next_run_at IS NULL OR next_run_at <= now())
                 ORDER BY next_run_at ASC NULLS FIRST, id ASC
                 LIMIT $1
                """,
                int(limit),
            )
        return [_decode(r) for r in rows]

    @staticmethod
    async def set_next_run(
        pool: asyncpg.Pool | None,
        row_id: int,
        next_run_at: datetime | None,
        *,
        error: str | None = None,
    ) -> None:
        """Zapíše přepočítaný termín (a případně důvod, proč žádný není)."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE scheduled_messages
                   SET next_run_at = $2, last_error = $3
                 WHERE id = $1
                """,
                int(row_id),
                next_run_at,
                (error[:1000] if error else None),
            )

    @staticmethod
    async def mark_sent(
        pool: asyncpg.Pool | None,
        row_id: int,
        *,
        sent_at: datetime,
        next_run_at: datetime | None,
        disable: bool = False,
    ) -> None:
        """
        Odesláno: posune `last_run_at`, počítadlo a termín dalšího běhu.

        ``disable`` je pro jednorázové zprávy — po odeslání se plán vypne, aby
        se nedal omylem spustit znovu tím, že někdo sáhne na `next_run_at`.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE scheduled_messages
                   SET last_run_at = $2,
                       next_run_at = $3,
                       run_count   = run_count + 1,
                       last_error  = NULL,
                       enabled     = CASE WHEN $4 THEN false ELSE enabled END
                 WHERE id = $1
                """,
                int(row_id),
                sent_at,
                next_run_at,
                bool(disable),
            )

    @staticmethod
    async def mark_failed(
        pool: asyncpg.Pool | None,
        row_id: int,
        error: str,
        *,
        next_run_at: datetime | None = None,
        disable: bool = False,
    ) -> None:
        """
        Nepovedlo se: uloží český důvod k řádku.

        `next_run_at` se posouvá i při chybě. Neposouvat ho by znamenalo, že
        plán se splatným termínem a smazaným kanálem se zkusí každých třicet
        vteřin donekonečna — a zaplní log.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE scheduled_messages
                   SET last_error  = $2,
                       next_run_at = $3,
                       enabled     = CASE WHEN $4 THEN false ELSE enabled END
                 WHERE id = $1
                """,
                int(row_id),
                str(error)[:1000],
                next_run_at,
                bool(disable),
            )

    @staticmethod
    async def create(
        pool: asyncpg.Pool | None,
        *,
        name: str,
        channel_id: int,
        payload: dict[str, Any] | None,
        schedule_kind: str,
        run_at: datetime | None = None,
        cron_expr: str | None = None,
        interval_min: int | None = None,
        enabled: bool = False,
        created_by: int | None = None,
    ) -> int | None:
        """INSERT (pomocník pro bota a testy; web si píše SQL sám)."""
        kind = str(schedule_kind).lower()
        if kind not in VALID_KINDS:
            raise ValueError(f"invalid schedule_kind: {schedule_kind!r}")
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO scheduled_messages
                    (name, channel_id, payload, schedule_kind, run_at, cron_expr,
                     interval_min, enabled, created_by)
                VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7, $8, $9)
                RETURNING id
                """,
                str(name)[:200],
                int(channel_id),
                json.dumps(payload or {}, ensure_ascii=False, default=str),
                kind,
                run_at,
                cron_expr,
                int(interval_min) if interval_min else None,
                bool(enabled),
                int(created_by) if created_by else None,
            )
        return int(row["id"]) if row else None

    @staticmethod
    async def counts(pool: asyncpg.Pool | None) -> dict[str, int]:
        """{'celkem', 'zapnuto', 'chybne'} — pro /diag a zdravotní přehled."""
        if pool is None:
            return {}
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE enabled) AS active,
                       count(*) FILTER (WHERE last_error IS NOT NULL) AS failing
                  FROM scheduled_messages
                """
            )
        if not row:
            return {}
        return {
            "celkem": int(row["total"]),
            "zapnuto": int(row["active"]),
            "chybne": int(row["failing"]),
        }


def _decode(row: Any) -> dict[str, Any]:
    """Řádek -> dict s `payload` zaručeně jako dict (asyncpg vrací jsonb textem)."""
    out = dict(row)
    payload = out.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            payload = {}
    out["payload"] = payload if isinstance(payload, dict) else {}
    return out
