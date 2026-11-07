"""Pure models and strict canonical identities for moderated Daily18 submissions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from bot.utils.daily18_redgifs import RedgifsMedia


class SubmissionStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    USED = "used"


class QueueSource(StrEnum):
    AUTO = "automatic"
    QUEUE = "submission"


class SubmissionCreateStatus(StrEnum):
    CREATED = "created"
    DUPLICATE = "duplicate"
    PENDING_LIMIT = "pending_limit"
    RATE_LIMIT = "rate_limit"


@dataclass(frozen=True)
class SubmissionSource:
    feed: str
    source_kind: str
    source_id: str
    canonical_url: str

    @property
    def media_key(self) -> str:
        return f"{self.source_kind}:{self.source_id}"


@dataclass(frozen=True)
class SubmissionRecord:
    id: int
    guild_id: int
    submitter_id: int | None
    feed: str
    source_kind: str
    source_id: str
    canonical_url: str
    tags: tuple[str, ...]
    note: str | None
    status: SubmissionStatus
    reviewer_id: int | None
    review_reason: str | None
    created_at: datetime
    reviewed_at: datetime | None
    used_at: datetime | None
    used_message_id: int | None

    @property
    def source(self) -> SubmissionSource:
        return SubmissionSource(
            feed=self.feed,
            source_kind=self.source_kind,
            source_id=self.source_id,
            canonical_url=self.canonical_url,
        )


@dataclass(frozen=True)
class SubmissionCreateResult:
    status: SubmissionCreateStatus
    submission_id: int | None = None


@dataclass(frozen=True)
class SubmissionRetentionResult:
    expired_pending: int = 0
    expired_approved: int = 0
    anonymized_rejected: int = 0
    anonymized_used: int = 0
    unlinked_posts: int = 0


@dataclass(frozen=True)
class ValidatedSubmission:
    source: SubmissionSource
    media_key: str
    tags: tuple[str, ...]
    redgifs: RedgifsMedia | None = None
    anime: dict[str, Any] | None = None
    attachment: bytes | None = None
    attachment_filename: str | None = None


@dataclass(frozen=True)
class SubmissionValidation:
    validated: ValidatedSubmission | None
    reason: str | None


# The only active RedGIFs room; the removed "kluk" and "sranda" no longer accept submissions.
_REDGIFS_FEEDS = frozenset({"holka"})
_ANIME_PATHS = {
    "danbooru.donmai.us": ("danbooru", ("posts",)),
    "konachan.com": ("konachan", ("post", "show")),
    "yande.re": ("yandere", ("post", "show")),
}


def _strict_parts(value: str) -> tuple[str, tuple[str, ...]]:
    if not isinstance(value, str) or not value:
        raise ValueError("URL chybi")
    if any(
        character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value
    ):
        raise ValueError("URL nesmi obsahovat whitespace ani control znaky")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("povoleno je pouze HTTPS")
    if parsed.username is not None or parsed.password is not None or parsed.port is not None:
        raise ValueError("URL nesmi obsahovat prihlaseni ani port")
    if parsed.hostname != parsed.hostname.encode("ascii", "strict").decode("ascii"):
        raise ValueError("hostname musi byt ASCII")
    raw_segments = tuple(parsed.path.split("/"))[1:]
    if not raw_segments or any(not segment for segment in raw_segments):
        raise ValueError("neplatna cesta")
    decoded = tuple(unquote(segment) for segment in raw_segments)
    if decoded != raw_segments or any("/" in segment or "\\" in segment for segment in decoded):
        raise ValueError("kodovane segmenty nejsou povoleny")
    return parsed.hostname.casefold(), raw_segments


def parse_submission_url(feed: str, value: str) -> SubmissionSource:
    """Parse one exact allowlisted post URL into its permanent canonical identity."""
    host, segments = _strict_parts(value)
    if feed in _REDGIFS_FEEDS:
        if host not in {"redgifs.com", "www.redgifs.com"} or len(segments) != 2:
            raise ValueError("feed prijima pouze RedGIFs post URL")
        path_prefix, ident = segments
        if (
            path_prefix != "watch"
            or not 1 <= len(ident) <= 64
            or not ident.isascii()
            or not ident.isalnum()
        ):
            raise ValueError("neplatne RedGIFs ID")
        return SubmissionSource(
            feed=feed,
            source_kind="redgifs",
            source_id=ident,
            canonical_url=f"https://www.redgifs.com/watch/{ident}",
        )
    if feed != "anime":
        raise ValueError("neznamy feed")
    configured = _ANIME_PATHS.get(host)
    if configured is None:
        raise ValueError("anime zdroj neni povolen")
    source_kind, prefix = configured
    if len(segments) != len(prefix) + 1 or segments[:-1] != prefix:
        raise ValueError("neplatna cesta anime postu")
    ident = segments[-1]
    if not ident.isascii() or not ident.isdigit():
        raise ValueError("anime ID musi byt kladne cislo")
    normalized_id = str(int(ident))
    if normalized_id == "0":
        raise ValueError("anime ID musi byt kladne cislo")
    path = "/".join((*prefix, normalized_id))
    return SubmissionSource(
        feed=feed,
        source_kind=source_kind,
        source_id=normalized_id,
        canonical_url=f"https://{host}/{path}",
    )


def validate_note(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if len(normalized) > 300:
        raise ValueError("poznamka muze mit nejvyse 300 znaku")
    return normalized


def choose_scheduled_source(
    last_source: QueueSource | str | None,
    has_approved: bool,
) -> QueueSource:
    """Alternate queue and automatic posts; a queue post never follows queue normally."""
    if not has_approved:
        return QueueSource.AUTO
    if last_source in {QueueSource.QUEUE, QueueSource.QUEUE.value}:
        return QueueSource.AUTO
    return QueueSource.QUEUE
