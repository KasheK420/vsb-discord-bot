"""Core verification tables that no other query module creates.

``users``, ``discord_profiles``, ``discord_user_stats``, ``verification_audit``
and ``cas_attributes_history`` predate the per-module ``ensure_schema``
convention and used to exist only because the production database had been
created by hand. A fresh install therefore could not verify anyone. The DDL
below mirrors production (checked against ``pg_dump --schema-only``) and is
idempotent, so running it against the live database is a no-op.
"""

from __future__ import annotations

import asyncpg

_DDL = """
CREATE TABLE IF NOT EXISTS users (
    id           BIGINT PRIMARY KEY,
    login        VARCHAR(10) NOT NULL UNIQUE,
    activity     SMALLINT DEFAULT 0,
    type         SMALLINT NOT NULL,
    verification VARCHAR(12) NOT NULL,
    real_name    VARCHAR(150),
    attributes   JSONB,
    verified_at  TIMESTAMP,
    created_at   TIMESTAMP DEFAULT now(),
    updated_at   TIMESTAMP DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_users_activity ON users (activity);
CREATE INDEX IF NOT EXISTS idx_users_type ON users (type);
CREATE INDEX IF NOT EXISTS idx_users_verified_at ON users (verified_at);
CREATE INDEX IF NOT EXISTS idx_users_attributes_gin ON users USING gin (attributes);

CREATE TABLE IF NOT EXISTS discord_profiles (
    discord_id         BIGINT PRIMARY KEY,
    username           TEXT NOT NULL,
    global_name        TEXT,
    discriminator      TEXT,
    locale             TEXT,
    country_code       CHAR(2),
    account_created_at TIMESTAMPTZ,
    account_age_days   NUMERIC(8, 2),
    is_bot             BOOLEAN DEFAULT false,
    avatar_hash        TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    attributes         JSONB,
    verification       VARCHAR(32),
    verified_at        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_discord_profiles_country ON discord_profiles (country_code);
CREATE INDEX IF NOT EXISTS idx_discord_profiles_username ON discord_profiles (username);

CREATE TABLE IF NOT EXISTS discord_user_stats (
    discord_id    BIGINT PRIMARY KEY
                  REFERENCES discord_profiles (discord_id) ON DELETE CASCADE,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    login_count   INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    join_count    INTEGER NOT NULL DEFAULT 0,
    last_login_ip INET,
    warnings      INTEGER NOT NULL DEFAULT 0,
    kicks         INTEGER NOT NULL DEFAULT 0,
    bans          INTEGER NOT NULL DEFAULT 0,
    timeouts      INTEGER NOT NULL DEFAULT 0,
    last_event_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS verification_audit (
    id            BIGSERIAL PRIMARY KEY,
    discord_id    BIGINT NOT NULL
                  REFERENCES discord_profiles (discord_id) ON DELETE CASCADE,
    login         TEXT NOT NULL,
    cas_username  TEXT NOT NULL,
    state_sha256  TEXT NOT NULL,
    ticket_sha256 TEXT NOT NULL,
    result        TEXT NOT NULL CHECK (result IN ('success', 'failure')),
    error_message TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_verification_audit_discord ON verification_audit (discord_id);
CREATE INDEX IF NOT EXISTS idx_verification_audit_login ON verification_audit (login);

CREATE TABLE IF NOT EXISTS cas_attributes_history (
    id          BIGSERIAL PRIMARY KEY,
    discord_id  BIGINT NOT NULL,
    login       TEXT NOT NULL,
    attributes  JSONB NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_cas_attr_hist_discord ON cas_attributes_history (discord_id);
CREATE INDEX IF NOT EXISTS idx_cas_attr_hist_login ON cas_attributes_history (login);
CREATE INDEX IF NOT EXISTS idx_cas_attr_hist_gin ON cas_attributes_history USING gin (attributes);
"""


class CoreSchemaQueries:
    @staticmethod
    async def ensure_schema(pool: asyncpg.Pool | None) -> None:
        if pool is None:
            return
        async with pool.acquire() as conn:
            await conn.execute(_DDL)
