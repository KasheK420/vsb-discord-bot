# bot/database/models/discord_profile.py
"""
DiscordProfile model (matches table: discord_profiles)
"""

from dataclasses import dataclass
from datetime import datetime


@dataclass
class DiscordProfile:
    discord_id: int
    username: str
    global_name: str | None = None
    discriminator: str | None = None
    locale: str | None = None
    country_code: str | None = None  # 2-letter country code
    account_created_at: datetime | None = None
    account_age_days: float | None = None
    is_bot: bool = False
    avatar_hash: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: dict) -> "DiscordProfile":
        return cls(
            discord_id=row["discord_id"],
            username=row["username"],
            global_name=row.get("global_name"),
            discriminator=row.get("discriminator"),
            locale=row.get("locale"),
            country_code=row.get("country_code"),
            account_created_at=row.get("account_created_at"),
            account_age_days=(
                float(row["account_age_days"]) if row.get("account_age_days") is not None else None
            ),
            is_bot=row.get("is_bot", False),
            avatar_hash=row.get("avatar_hash"),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
        )
