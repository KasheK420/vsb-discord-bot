# bot/database/queries/user_queries.py
"""
bot/database/queries/user_queries.py
User-related database queries for PostgreSQL
"""

import json

import asyncpg

from ..models.user import User


class UserQueries:
    def __init__(self, db_pool: asyncpg.Pool):
        self.pool = db_pool

    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool) -> None:
        """Create the users table if missing.

        Nothing else creates it automatically (alembic is disabled and
        schema.sql is never mounted), so on a fresh database the CAS
        verification flow crashed with UndefinedTableError. ``id`` is BIGINT —
        every caller binds a Python int Discord snowflake.
        """
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute("""
            CREATE TABLE IF NOT EXISTS users(
              id BIGINT PRIMARY KEY,
              login VARCHAR(64) NOT NULL UNIQUE,
              activity SMALLINT DEFAULT 0,
              type SMALLINT NOT NULL,
              verification VARCHAR(64) NOT NULL,
              real_name VARCHAR(150),
              attributes JSONB,
              verified_at TIMESTAMP,
              created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
              updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """)
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_activity ON users(activity);")
            await conn.execute("CREATE INDEX IF NOT EXISTS idx_users_type ON users(type);")

    async def get_user_by_id(self, user_id: int) -> User | None:
        """Get user by Discord ID (BIGINT)"""
        query = "SELECT * FROM users WHERE id = $1"
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(query, user_id)
            return User.from_row(dict(row)) if row else None

    async def get_user_by_login(self, login: str) -> User | None:
        """Get user by VSB login"""
        query = "SELECT * FROM users WHERE login = $1"
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(query, login.lower())
            return User.from_row(dict(row)) if row else None

    async def upsert_user(self, user: User) -> None:
        """Insert or update user"""
        query = """
            INSERT INTO users (
                id, login, activity, type, verification, 
                real_name, attributes, verified_at, created_at, updated_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, NOW(), NOW())
            ON CONFLICT (id) DO UPDATE SET
                login = EXCLUDED.login,
                activity = EXCLUDED.activity,
                type = EXCLUDED.type,
                real_name = EXCLUDED.real_name,
                attributes = EXCLUDED.attributes,
                verified_at = EXCLUDED.verified_at,
                updated_at = NOW()
        """
        attributes_json = json.dumps(user.attributes) if user.attributes else None
        async with self.pool.acquire() as conn:
            await conn.execute(
                query,
                int(user.id),
                user.login,
                user.activity,
                user.type,
                user.verification,
                user.real_name,
                attributes_json,
                user.verified_at,
            )

    async def update_user_activity(self, user_id: int, activity: int) -> None:
        """Update user activity status"""
        query = "UPDATE users SET activity = $1, updated_at = NOW() WHERE id = $2"
        async with self.pool.acquire() as conn:
            await conn.execute(query, activity, user_id)

    async def get_all_active_users(self) -> list[User]:
        """Get all active users"""
        query = """
            SELECT * FROM users WHERE activity = 1
            ORDER BY verified_at DESC
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query)
            return [User.from_row(dict(row)) for row in rows]

    async def get_users_by_type(self, user_type: int) -> list[User]:
        """Get users by type (0=student, 2=teacher)"""
        query = """
            SELECT * FROM users 
            WHERE type = $1 AND activity = 1
            ORDER BY login
        """
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(query, user_type)
            return [User.from_row(dict(row)) for row in rows]
