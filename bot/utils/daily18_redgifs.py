"""Pure RedGIFs selection policies for Daily18.

This module only decides whether metadata is suitable.  Fetching media and
redirect/DNS validation intentionally belong to the transport layer.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from itertools import pairwise
from random import Random
from typing import Any
from urllib.parse import urlparse

from bot.utils.daily18_logic import je_zakazany_tag
from bot.utils.daily18_rating import LearningProfile


@dataclass(frozen=True)
class RedgifsQueryRule:
    query: str
    required_all: frozenset[str] = frozenset()
    required_any: frozenset[str] = frozenset()
    weight: int = 1


@dataclass(frozen=True)
class RedgifsFeedPolicy:
    key: str
    rules: tuple[RedgifsQueryRule, ...]
    focus_any: frozenset[str]


@dataclass(frozen=True)
class RedgifsMedia:
    id: str
    video: str
    video_sd: str | None
    poster: str
    author: str
    page_url: str
    query: str
    tags: tuple[str, ...]
    key: str
    quality: int
    duration_seconds: float | None


@dataclass(frozen=True)
class CandidateDecision:
    media: RedgifsMedia | None
    reason: str | None


@dataclass
class SelectionDiagnostics:
    rejected: Counter[str] = field(default_factory=Counter)
    query: str | None = None
    selected_id: str | None = None

    def reject(self, reason: str) -> None:
        self.rejected[reason] += 1


#: Female signals: rules whose tag does not determine gender on its own (e.g.
#: „Outdoor") must additionally have at least one of these, so nothing else slips
#: into „Holky dne".
_ZENSKE_SIGNALY = frozenset({"female", "natural tits", "milf", "boobs", "tits", "pussy"})

#: The „kluk" and „sranda" channels were removed; only RedGIFs „holka" remains.
#: Every query must pass the same age and consent blocklists below, which is why
#: age-ambiguous categories such as „Petite" or „Teen" are deliberately missing here.
REDGIFS_POLICIES = {
    "holka": RedgifsFeedPolicy(
        key="holka",
        rules=(
            RedgifsQueryRule("Solo Female", frozenset({"solo", "female"}), weight=4),
            RedgifsQueryRule("Natural Tits", frozenset({"natural tits"}), weight=3),
            RedgifsQueryRule("MILF", frozenset({"milf"}), weight=2),
            RedgifsQueryRule("Boobs", frozenset({"boobs"}), weight=1),
            RedgifsQueryRule("Amateur", frozenset({"amateur"}), _ZENSKE_SIGNALY, 2),
            RedgifsQueryRule("Lingerie", frozenset({"lingerie"}), _ZENSKE_SIGNALY, 2),
            RedgifsQueryRule("Redhead", frozenset({"redhead"}), _ZENSKE_SIGNALY, 1),
            RedgifsQueryRule("Blonde", frozenset({"blonde"}), _ZENSKE_SIGNALY, 1),
            RedgifsQueryRule("Brunette", frozenset({"brunette"}), _ZENSKE_SIGNALY, 1),
            RedgifsQueryRule("Curvy", frozenset({"curvy"}), _ZENSKE_SIGNALY, 1),
            RedgifsQueryRule("Big Ass", frozenset({"big ass"}), _ZENSKE_SIGNALY, 1),
            RedgifsQueryRule("Shower", frozenset({"shower"}), _ZENSKE_SIGNALY, 1),
            RedgifsQueryRule("Outdoor", frozenset({"outdoor"}), _ZENSKE_SIGNALY, 1),
        ),
        focus_any=_ZENSKE_SIGNALY,
    ),
}

AGE_AMBIGUOUS = frozenset(
    {
        "teen",
        "teens",
        "teenager",
        "young",
        "young looking",
        "barely legal",
        "schoolgirl",
        "schoolboy",
    }
)
CONSENT_RISK = frozenset(
    {
        "rape",
        "forced",
        "non consent",
        "drugged",
        "sleeping",
        "hidden cam",
        "hidden camera",
        "unaware",
        "blackmail",
        "incest",
    }
)
_REDGIFS_ID = re.compile(r"[A-Za-z0-9]{1,64}")


def normalizuj_tag(value: str) -> str:
    """Return the comparison form while retaining meaningful slash notation."""
    value = unicodedata.normalize("NFKC", value).casefold().strip()
    return re.sub(r"[\s_-]+", " ", value)


def _bezpecnostni_vyrazy(tags: frozenset[str]) -> frozenset[str]:
    """Extract bounded safety words and adjacent phrases without changing feed matching."""
    terms = set(tags)
    for tag in tags:
        words = re.findall(r"[a-z0-9]+", tag)
        terms.update(words)
        terms.update(f"{left} {right}" for left, right in pairwise(words))
    return frozenset(terms)


def _unsafe_reason(tags: frozenset[str]) -> str | None:
    """Apply the shared hard blocklist and RedGIFs-specific age/consent gates."""
    terms = _bezpecnostni_vyrazy(tags)
    if terms & AGE_AMBIGUOUS or any(re.fullmatch(r"(?:[0-9]|1[0-7])", term) for term in terms):
        return "unsafe_age"
    if terms & CONSENT_RISK:
        return "unsafe_consent"
    if any(je_zakazany_tag(term) is not None for term in terms):
        return "unsafe_extreme"
    return None


def is_allowed_redgifs_media_url(value: str) -> bool:
    """Allow only direct HTTPS URLs on RedGIFs-controlled hostnames."""
    try:
        parsed = urlparse(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme != "https" or not hostname or port is not None:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    hostname = hostname.casefold().rstrip(".")
    if hostname == "redgifs.com":
        return True
    if not hostname.endswith(".redgifs.com"):
        return False
    subdomain = hostname.removesuffix(".redgifs.com")
    label = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
    return bool(subdomain) and all(label.fullmatch(part) for part in subdomain.split("."))


def canonical_redgifs_page_url(ident: str) -> str | None:
    """Return the one safe RedGIFs watch URL for an ASCII alphanumeric ID."""
    if _REDGIFS_ID.fullmatch(ident) is None:
        return None
    return f"https://www.redgifs.com/watch/{ident}"


def _profile_multiplier(
    policy: RedgifsFeedPolicy, rule: RedgifsQueryRule, profile: LearningProfile | None
) -> float:
    if profile is None or not profile.is_active_for(policy.key):
        return 1.0
    return profile.rule_multiplier(rule.query)


def serad_pravidla(
    policy: RedgifsFeedPolicy, rng: Random, *, profile: LearningProfile | None = None
) -> list[RedgifsQueryRule]:
    """Return an Efraimidis-Spirakis weighted random permutation of the rules."""
    return sorted(
        policy.rules,
        key=lambda rule: -math.log(max(rng.random(), 1e-12))
        / (rule.weight * _profile_multiplier(policy, rule, profile)),
    )


def effective_score(media: RedgifsMedia, profile: LearningProfile | None) -> float:
    """Add only bounded, allowlisted affinities after candidate hard-gate approval."""
    return float(media.quality) + (profile.tag_bonus(media.tags) if profile is not None else 0.0)


def posud_kandidata(
    raw: dict[str, Any],
    policy: RedgifsFeedPolicy,
    rule: RedgifsQueryRule,
    seen: set[str],
) -> CandidateDecision:
    """Fail closed when RedGIFs metadata does not prove a candidate is safe."""
    raw_ident = raw.get("id")
    raw_author = raw.get("userName")
    if type(raw_ident) is not str or type(raw_author) is not str:
        return CandidateDecision(None, "missing_identity")
    ident = raw_ident.strip()
    author = raw_author.strip()
    if not ident or not author:
        return CandidateDecision(None, "missing_identity")
    page_url = canonical_redgifs_page_url(ident)
    if page_url is None:
        return CandidateDecision(None, "invalid_identity")
    if raw.get("verified") is not True:
        return CandidateDecision(None, "unverified")
    if raw.get("published") is not True:
        return CandidateDecision(None, "unpublished")

    raw_tags = raw.get("tags")
    if type(raw_tags) is not list or not raw_tags:
        return CandidateDecision(None, "missing_tags")
    if any(type(tag) is not str or not tag.strip() for tag in raw_tags):
        return CandidateDecision(None, "missing_tags")
    tags = frozenset(normalizuj_tag(tag) for tag in raw_tags)

    unsafe = _unsafe_reason(tags)
    if unsafe is not None:
        return CandidateDecision(None, unsafe)
    if not rule.required_all.issubset(tags):
        return CandidateDecision(None, "rule_mismatch")
    if rule.required_any and not (rule.required_any & tags):
        return CandidateDecision(None, "rule_mismatch")
    if not (policy.focus_any & tags):
        return CandidateDecision(None, "rule_mismatch")

    key = f"redgifs:{ident}"
    if key in seen:
        return CandidateDecision(None, "already_seen")

    raw_urls = raw.get("urls")
    urls: dict[str, Any] = raw_urls if isinstance(raw_urls, dict) else {}
    hd = str(urls.get("hd") or "")
    sd = str(urls.get("sd") or "")
    poster = str(urls.get("poster") or urls.get("thumbnail") or "")
    video = hd or sd
    if (
        not is_allowed_redgifs_media_url(video)
        or not is_allowed_redgifs_media_url(poster)
        or (sd and not is_allowed_redgifs_media_url(sd))
    ):
        return CandidateDecision(None, "missing_media")

    duration: float | None = None
    if "duration" in raw:
        duration_raw = raw["duration"]
        if type(duration_raw) not in (int, float):
            return CandidateDecision(None, "invalid_duration")
        duration = float(duration_raw)
        if not math.isfinite(duration) or duration <= 0 or duration > 120:
            return CandidateDecision(None, "invalid_duration")
    quality = 2 if "solo" in tags else 0
    quality += 2 if hd.startswith("https://") else 0
    quality += 1
    if duration is not None and 4 <= duration <= 45:
        quality += 1

    return CandidateDecision(
        RedgifsMedia(
            id=ident,
            video=video,
            video_sd=sd or None,
            poster=poster,
            author=author,
            page_url=page_url,
            query=rule.query,
            tags=tuple(sorted(tags)),
            key=key,
            quality=quality,
            duration_seconds=duration,
        ),
        None,
    )


def vyber_kandidata(
    raw_items: list[dict[str, Any]],
    policy: RedgifsFeedPolicy,
    rule: RedgifsQueryRule,
    seen: set[str],
    rng: Random,
    *,
    profile: LearningProfile | None = None,
) -> tuple[RedgifsMedia | None, SelectionDiagnostics]:
    """Pick from the highest-quality eligible RedGIFs metadata candidates."""
    diagnostics = SelectionDiagnostics(query=rule.query)
    accepted: dict[str, RedgifsMedia] = {}
    for raw in raw_items:
        decision = posud_kandidata(raw, policy, rule, seen)
        if decision.reason is not None:
            diagnostics.reject(decision.reason)
        elif decision.media is not None:
            accepted[decision.media.id] = decision.media
    if not accepted:
        return None, diagnostics
    max_effective_score = max(effective_score(media, profile) for media in accepted.values())
    best = [
        media
        for media in accepted.values()
        if effective_score(media, profile) >= max_effective_score - 1.0
    ]
    selected = rng.choice(best)
    diagnostics.selected_id = selected.id
    return selected, diagnostics
