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
