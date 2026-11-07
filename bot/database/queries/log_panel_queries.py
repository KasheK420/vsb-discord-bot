# bot/database/queries/log_panel_queries.py
#
# Persistent panels in the admin channel: where they live and what fills them.
#
# The message ID must survive a restart. Without it every deploy (and Watchtower
# does several a day) would create a new panel and dead copies would pile up in
# the channel - exactly what panels are meant to avoid. `update_status` in
# EmbedLogger keeps the ID only in memory, which is right for the run panel (it
# should be created anew after a restart) and wrong for the overview.
#
# Overview numbers are read **from the database, not from in-memory counters**.
# The web shows the same tables, so the two places cannot drift apart - and half
# the code does not need to be instrumented for it.
from __future__ import annotations

import logging

import asyncpg

logger = logging.getLogger(__name__)


class LogPanelQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS log_panels(
              klic        TEXT PRIMARY KEY,
              channel_id  BIGINT NOT NULL,
              message_id  BIGINT NOT NULL,
              updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """)

    @staticmethod
    async def nacti(pool: asyncpg.Pool | None, klic: str) -> tuple[int, int] | None:
        """(channel_id, message_id) of the remembered panel, or ``None``."""
        if pool is None:
            return None
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT channel_id, message_id FROM log_panels WHERE klic=$1", klic
            )
        return (int(row["channel_id"]), int(row["message_id"])) if row else None

    @staticmethod
    async def zapamatuj(
        pool: asyncpg.Pool | None, klic: str, channel_id: int, message_id: int
    ) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO log_panels(klic, channel_id, message_id) VALUES ($1, $2, $3)
                ON CONFLICT (klic) DO UPDATE
                  SET channel_id = EXCLUDED.channel_id,
                      message_id = EXCLUDED.message_id,
                      updated_at = now()
                """,
                klic,
                channel_id,
                message_id,
            )

    @staticmethod
    async def zapomen(pool: asyncpg.Pool | None, klic: str) -> None:
        """Someone deleted the panel - forget it so a new one is posted next time."""
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM log_panels WHERE klic=$1", klic)

    @staticmethod
    async def cisla(pool: asyncpg.Pool | None) -> dict:
        """Numbers for the overview. One pass so the panel does not load the DB.

        Missing values stay ``None``, not zero: the panel then shows them as a
        dash. If "unknown" were shown as zero, during a database outage it would
        claim nobody verified today - which is worse than admitting it does not
        know.
        """
        prazdno = {
            "overenych": None,
            "neoverenych": None,
            "overeno_dnes": None,
            "zasahu_dnes": None,
            "chyb_dnes": None,
            "varovani_dnes": None,
        }
        if pool is None:
            return prazdno
        try:
            async with pool.acquire() as conn:
                uziv = await conn.fetchrow("""
                    SELECT count(*) FILTER (WHERE activity = 1)                      AS overenych,
                           count(*) FILTER (WHERE activity IS DISTINCT FROM 1)       AS neoverenych,
                           count(*) FILTER (
                               WHERE verified_at >= date_trunc('day', now())
                           )                                                          AS dnes
                    FROM users
                    """)
                zasahy = await conn.fetchval(
                    "SELECT count(*) FROM moderation_actions "
                    "WHERE created_at >= date_trunc('day', now())"
                )
                logy = await conn.fetchrow("""
                    SELECT count(*) FILTER (WHERE level = 'ERROR')   AS chyb,
                           count(*) FILTER (WHERE level = 'WARNING') AS varovani
                    FROM bot_logs
                    WHERE created_at >= date_trunc('day', now())
                    """)
        except Exception as e:
            logger.warning("[Panel] čísla se nepovedlo načíst: %s", e)
            return prazdno

        return {
            "overenych": int(uziv["overenych"] or 0),
            "neoverenych": int(uziv["neoverenych"] or 0),
            "overeno_dnes": int(uziv["dnes"] or 0),
            "zasahu_dnes": int(zasahy or 0),
            "chyb_dnes": int(logy["chyb"] or 0),
            "varovani_dnes": int(logy["varovani"] or 0),
        }

    @staticmethod
    async def verejna_cisla(pool: asyncpg.Pool | None) -> dict:
        """Numbers for the public panel.

        A different set than `cisla()` on purpose: only what makes sense to a
        server member belongs here. How many errors are in the log today does not
        interest them and looks worse than things actually are.
        """
        prazdno = {"overenych": None, "zprav_celkem": None, "aktivnich_dnes": None}
        if pool is None:
            return prazdno
        try:
            async with pool.acquire() as conn:
                overenych = await conn.fetchval("SELECT count(*) FROM users WHERE activity = 1")
                statistiky = await conn.fetchrow("""
                    SELECT COALESCE(SUM(message_count), 0) AS zprav,
                           count(*) FILTER (
                               WHERE last_seen_at >= date_trunc('day', now())
                           )                                AS dnes
                    FROM discord_user_stats
                    """)
        except Exception as e:
            logger.warning("[Panel] veřejná čísla se nepovedlo načíst: %s", e)
            return prazdno
        return {
            "overenych": int(overenych or 0),
            "zprav_celkem": int(statistiky["zprav"] or 0),
            "aktivnich_dnes": int(statistiky["dnes"] or 0),
        }
