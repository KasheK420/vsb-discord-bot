"""PostgreSQL connection pool shared by the whole bot.

Schema is not managed here: every query module creates and evolves its own
tables in an idempotent ``ensure_schema()`` that runs at startup
(``CoreSchemaQueries`` covers the verification tables).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import asyncpg

from ..services.logging_service import LogLevel
from ..utils.config import Config

logger = logging.getLogger(__name__)

POOL_MIN_SIZE = 10
POOL_MAX_SIZE = 20
COMMAND_TIMEOUT_S = 60
CONNECT_ATTEMPTS = 30


class DatabaseService:
    """Owns the asyncpg pool: waits for the server, creates the pool, closes it."""

    def __init__(self, config: Config):
        self.config = config
        self.pool: asyncpg.Pool | None = None
        self.embed_logger = None
        self.connection_stats: dict = {
            "connections_created": 0,
            "connections_failed": 0,
            "queries_executed": 0,
            "queries_failed": 0,
            "startup_time": None,
        }
        self.db_host = config.db_host
        self.db_port = config.db_port
        self.db_name = config.db_name
        self.db_user = config.db_user
        self.db_password = config.db_password

    def set_logger(self, embed_logger) -> None:
        self.embed_logger = embed_logger

    async def initialize(self) -> asyncpg.Pool:
        """Wait until PostgreSQL accepts connections, then create the pool."""
        start_time = datetime.utcnow()
        self.connection_stats["startup_time"] = start_time
        logger.info("Initializing database service...")
        try:
            await self._wait_for_database()
            self.pool = await self._create_connection_pool()
        except Exception as e:
            elapsed = (datetime.utcnow() - start_time).total_seconds()
            logger.error(f"Failed to initialize database after {elapsed:.2f}s: {e}")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Database Service",
                    error=e,
                    context=f"Database initialization failed after {elapsed:.2f}s",
                )
            raise
        elapsed = (datetime.utcnow() - start_time).total_seconds()
        logger.info(f"Database service initialized successfully in {elapsed:.2f}s")
        return self.pool

    async def _wait_for_database(self) -> None:
        """Retry for up to CONNECT_ATTEMPTS seconds (the DB container may still be starting)."""
        logger.info(f"Checking if database '{self.db_name}' exists...")
        for attempt in range(1, CONNECT_ATTEMPTS + 1):
            try:
                conn = await asyncpg.connect(
                    host=self.db_host,
                    port=self.db_port,
                    user=self.db_user,
                    password=self.db_password,
                    database=self.db_name,
                )
                try:
                    version = await conn.fetchval("SELECT version()")
                finally:
                    await conn.close()
                logger.info(f"Database '{self.db_name}' is ready - PostgreSQL: {version[:50]}...")
                self.connection_stats["connections_created"] += 1
                return
            except Exception as e:
                self.connection_stats["connections_failed"] += 1
                if attempt == CONNECT_ATTEMPTS:
                    logger.error(f"Failed to connect to database after {attempt} attempts: {e}")
                    raise
                logger.info(
                    f"Database not ready (attempt {attempt}/{CONNECT_ATTEMPTS}), waiting... Error: {e}"
                )
                await asyncio.sleep(1)

    async def _create_connection_pool(self) -> asyncpg.Pool:
        logger.info(f"Creating connection pool to {self.db_host}:{self.db_port}/{self.db_name}")
        try:
            pool = await asyncpg.create_pool(
                host=self.db_host,
                port=self.db_port,
                user=self.db_user,
                password=self.db_password,
                database=self.db_name,
                min_size=POOL_MIN_SIZE,
                max_size=POOL_MAX_SIZE,
                command_timeout=COMMAND_TIMEOUT_S,
            )
            async with pool.acquire() as conn:
                current_db = await conn.fetchval("SELECT current_database()")
            if current_db != self.db_name:
                await pool.close()
                raise RuntimeError(
                    f"Connected to wrong database: {current_db}, expected: {self.db_name}"
                )
            logger.info(f"Connected to database: {current_db}")
            self.connection_stats["connections_created"] += 1
            return pool
        except Exception as e:
            logger.error(f"Failed to create connection pool: {e}")
            self.connection_stats["connections_failed"] += 1
            raise

    async def close(self) -> None:
        logger.info("Closing database connections...")
        if self.pool:
            try:
                await self.pool.close()
                logger.info("Connection pool closed")
            except Exception as e:
                logger.error(f"Error closing connection pool: {e}")
                if self.embed_logger:
                    await self.embed_logger.log_custom(
                        service="Database Service",
                        title="Database Shutdown with Errors",
                        description="Closing the connection pool failed",
                        level=LogLevel.ERROR,
                        fields={"Error": str(e)},
                    )
        logger.info("Database service shutdown complete")

    async def health_check(self) -> bool:
        if not self.pool:
            return False
        try:
            async with self.pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            self.connection_stats["queries_executed"] += 1
            return True
        except Exception as e:
            logger.error(f"Database health check failed: {e}")
            self.connection_stats["queries_failed"] += 1
            return False

    async def execute_query(self, query: str, *args, fetch_type: str = "val"):
        """Run one query; ``fetch_type`` is ``val`` / ``row`` / ``all`` / anything else = execute."""
        if not self.pool:
            raise RuntimeError("Database not initialized")
        try:
            async with self.pool.acquire() as conn:
                if fetch_type == "val":
                    result = await conn.fetchval(query, *args)
                elif fetch_type == "row":
                    result = await conn.fetchrow(query, *args)
                elif fetch_type == "all":
                    result = await conn.fetch(query, *args)
                else:
                    result = await conn.execute(query, *args)
            self.connection_stats["queries_executed"] += 1
            return result
        except Exception as e:
            self.connection_stats["queries_failed"] += 1
            logger.error(f"Query execution failed: {e}")
            raise

    async def get_stats(self) -> dict:
        stats = dict(self.connection_stats)
        if stats["startup_time"]:
            stats["uptime_seconds"] = (datetime.utcnow() - stats["startup_time"]).total_seconds()
            stats["startup_time"] = stats["startup_time"].isoformat()
        if self.pool:
            stats.update(
                {
                    "pool_size": self.pool.get_size(),
                    "pool_max_size": self.pool.get_max_size(),
                    "pool_min_size": self.pool.get_min_size(),
                }
            )
            try:
                async with self.pool.acquire() as conn:
                    stats["database_size"] = await conn.fetchval(
                        "SELECT pg_size_pretty(pg_database_size($1))", self.db_name
                    )
                    stats["active_connections"] = await conn.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = $1", self.db_name
                    )
            except Exception as e:
                stats["stats_error"] = str(e)
        return stats


database_service = DatabaseService(Config())


def get_database_service() -> DatabaseService:
    """Legacy accessor; prefer importing ``database_service`` directly."""
    return database_service


def get_pool() -> asyncpg.Pool | None:
    """Legacy accessor; prefer ``database_service.pool``."""
    return database_service.pool


__all__ = ["DatabaseService", "database_service", "get_database_service", "get_pool"]
