"""Query classes: one module per feature, each with its own idempotent ``ensure_schema``."""

from .cas_attributes_history_queries import CASAttributesHistoryQueries
from .discord_profile_queries import DiscordProfileQueries
from .discord_stats_queries import DiscordStatsQueries
from .economy_queries import EconomyQueries
from .hof_queries import HOFQueries
from .kb_queries import KBQueries
from .shame_queries import ShameQueries
from .user_queries import UserQueries
from .verification_audit_queries import VerificationAuditQueries

__all__ = [
    "CASAttributesHistoryQueries",
    "DiscordProfileQueries",
    "DiscordStatsQueries",
    "EconomyQueries",
    "HOFQueries",
    "KBQueries",
    "ShameQueries",
    "UserQueries",
    "VerificationAuditQueries",
]
