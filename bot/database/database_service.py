"""PostgreSQL connection pool shared by the whole bot.

Schema is not managed here: every query module creates and evolves its own
tables in an idempotent ``ensure_schema()`` that runs at startup
(``CoreSchemaQueries`` covers the verification tables).
"""

from __future__ import annotations

import asyncio
import logging
import time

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
        self.db_host = config.db_host
        self.db_port = config.db_port
        self.db_name = config.db_name
        self.db_user = config.db_user
        self.db_password = config.db_password

    def set_logger(self, embed_logger) -> None:
        """Attach the Discord embed logger used to report failures."""
        self.embed_logger = embed_logger

    async def initialize(self) -> asyncpg.Pool:
        """Wait until PostgreSQL accepts connections, then create the pool."""
        start_time = time.monotonic()
        logger.info("Initializing database service...")
        try:
            await self._wait_for_database()
            self.pool = await self._create_connection_pool()
        except Exception as e:
            elapsed = time.monotonic() - start_time
            logger.error(f"Failed to initialize database after {elapsed:.2f}s: {e}")
            if self.embed_logger:
                await self.embed_logger.log_error(
                    service="Database Service",
                    error=e,
                    context=f"Database initialization failed after {elapsed:.2f}s",
                )
            raise
        elapsed = time.monotonic() - start_time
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
                return
            except Exception as e:
                if attempt == CONNECT_ATTEMPTS:
                    logger.error(f"Failed to connect to database after {attempt} attempts: {e}")
                    raise
                logger.info(
                    f"Database not ready (attempt {attempt}/{CONNECT_ATTEMPTS}), waiting... Error: {e}"
                )
                await asyncio.sleep(1)

    async def _create_connection_pool(self) -> asyncpg.Pool:
        logger.info(f"Creating connection pool to {self.db_host}:{self.db_port}/{self.db_name}")
        pool: asyncpg.Pool | None = None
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
            return pool
        except Exception as e:
            logger.error(f"Failed to create connection pool: {e}")
            if pool is not None:
                # Do not leak the pool's connections when the sanity check fails.
                await pool.close()
            raise

    async def close(self) -> None:
        """Close the pool (idempotent, never raises)."""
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
        """True when a trivial query succeeds on a pooled connection."""
        if not self.pool:
            return False
        try:
            async with self.pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            return True
        except Exception as e:
            logger.error(f"Database health check failed: {e}")
            return False


database_service = DatabaseService(Config())


def get_database_service() -> DatabaseService:
    """Legacy accessor; prefer importing ``database_service`` directly."""
    return database_service


__all__ = ["DatabaseService", "database_service", "get_database_service"]
