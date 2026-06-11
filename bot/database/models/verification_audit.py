# bot/database/models/verification_audit.py
"""
VerificationAudit model (matches table: verification_audit)
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

ResultType = Literal["success", "failure"]


@dataclass
class VerificationAudit:
    id: int | None
    discord_id: int
    login: str
    cas_username: str
    state_sha256: str
    ticket_sha256: str
    result: ResultType
    error_message: str | None = None
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: dict) -> "VerificationAudit":
        return cls(
            id=row.get("id"),
            discord_id=row["discord_id"],
            login=row["login"],
            cas_username=row["cas_username"],
            state_sha256=row["state_sha256"],
            ticket_sha256=row["ticket_sha256"],
            result=row["result"],
            error_message=row.get("error_message"),
            created_at=row.get("created_at"),
        )
