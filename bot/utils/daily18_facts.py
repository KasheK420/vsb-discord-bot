"""Pure parsing and presentation of Wikimedia's "on this day" events."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from random import Random
from urllib.parse import urlparse

WIKIPEDIA_LICENSE_URL = "https://creativecommons.org/licenses/by-sa/4.0/"
MAX_FACT_FIELD = 1024

_DARK_TOPICS = frozenset(
    {
        "abuse",
        "accident",
        "attack",
        "assault",
        "bomb",
        "bombardovani",
        "conflict",
        "crime",
        "crimes",
        "crash",
        "dead",
        "death",
        "deaths",
        "died",
        "dies",
        "disaster",
        "disease",
        "dying",
        "execution",
        "genocide",
        "illness",
        "illnesses",
        "killed",
        "murder",
        "murdered",
        "nazismus",
        "rape",
        "suicide",
        "terrorism",
        "valka",
        "victim",
        "war",
        "wars",
        "zabiti",
        "zabil",
        "zabili",
        "zlocin",
        "utok",
        "vrazda",
        "popraven",
        "umrti",
        "nehoda",
        "havarie",
        "katastrofa",
        "konflikt",
        "nemoc",
        "nemoci",
        "zemrel",
        "zemrela",
        "zemreli",
    }
)
_DARK_PREFIXES = (
    "attack",
    "bomb",
    "crash",
    "disease",
    "disaster",
    "conflict",
    "accident",
    "kill",
    "murder",
    "rape",
    "suicid",
    "terror",
    "tortur",
    "havar",
    "katastrof",
    "nehod",
    "poprav",
    "umr",
    "utoc",
    "valk",
    "vrazd",
    "zabit",
    "zemr",
    "zlocin",
)
_DARK_EXECUTION_FORMS = frozenset(
    {"execute", "executed", "executes", "executing", "execution", "executions"}
)
_INAPPROPRIATE_TOKENS = frozenset(
    {"porn", "porna", "pornem", "pornu", "sex", "sexem", "sexi", "sexu", "sexy"}
)
_INAPPROPRIATE_PREFIXES = ("erotic", "erotik", "pornograf", "porno", "sexual")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "ale",
        "by",
        "bych",
        "bychom",
        "byl",
        "byla",
        "byli",
        "bylo",
        "byly",
        "bys",
        "byste",
        "co",
        "do",
        "for",
        "from",
        "i",
        "in",
        "is",
        "jak",
        "jako",
        "je",
        "jsi",
        "jsme",
        "jsou",
        "kde",
        "kdo",
        "kdy",
        "ktera",
        "ktere",
        "kteri",
        "ktereho",
        "kterou",
        "ktery",
        "kterych",
        "kterym",
        "na",
        "nebo",
        "o",
        "of",
        "on",
        "po",
        "pro",
        "s",
        "se",
        "the",
        "ta",
        "tato",
        "ten",
        "tento",
        "to",
        "toto",
        "u",
        "v",
        "ve",
        "with",
        "z",
        "za",
        "ze",
    }
)
_TOPIC_WORDS = {
    "science": frozenset(
        {
            "astronom",
            "astronomie",
            "biologie",
            "chemie",
            "fyzika",
            "magneticke",
            "medicine",
            "planet",
            "space",
            "vesmir",
            "zatmeni",
        }
    ),
    "culture": frozenset(
        {
            "architektura",
            "divadlo",
            "film",
            "hudba",
            "kniha",
            "kulturni",
            "literatura",
            "museum",
            "muzeum",
            "vystava",
        }
    ),
    "technology": frozenset(
        {
            "computer",
            "internet",
            "letectvi",
            "programovani",
            "robot",
            "software",
            "technology",
            "technologie",
            "vynalez",
        }
    ),
}
_TOKEN_RE = re.compile(r"[^\W\d_]+", re.UNICODE)


@dataclass(frozen=True)
class DailyFact:
    key: str
    year: int
    text: str
    source_url: str
    score: int


def _fact_key(year: int, text: str, source_url: str) -> str:
    digest = hashlib.sha256(f"{year}\0{text}\0{source_url}".encode()).hexdigest()
    return f"wikimedia:{digest}"


def formatuj_fakt(fact: DailyFact) -> str:
    value = (
        f"**{fact.year}:** {fact.text}\n"
        f"[Ověřit na Wikipedii]({fact.source_url}) · "
        f"[CC BY-SA 4.0]({WIKIPEDIA_LICENSE_URL})"
    )
    if len(value) > MAX_FACT_FIELD:
        raise ValueError("fact field exceeds Discord limit")
    return value


def _normalized_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    if not normalized:
        return None
    if normalized[-1] not in ".!?…":
        normalized += "."
    return normalized


def _tokens(value: str) -> set[str]:
    folded = unicodedata.normalize("NFKD", value.casefold())
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    return set(_TOKEN_RE.findall(folded))


def _is_dark(tokens: set[str]) -> bool:
    return any(
        token in _DARK_TOPICS
        or token in _DARK_EXECUTION_FORMS
        or token in _INAPPROPRIATE_TOKENS
        or token.startswith(_DARK_PREFIXES)
        or token.startswith(_INAPPROPRIATE_PREFIXES)
        for token in tokens
    )


def _source_url(page: object) -> str | None:
    if not isinstance(page, dict):
        return None
    content_urls = page.get("content_urls")
    if not isinstance(content_urls, dict):
        return None
    desktop = content_urls.get("desktop")
    if not isinstance(desktop, dict):
        return None
    url = desktop.get("page")
    if not isinstance(url, str):
        return None
    url = url.strip()
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or host != "cs.wikipedia.org"
        or not parsed.path.startswith("/wiki/")
        or len(parsed.path) <= len("/wiki/")
    ):
        return None
    return url


def _score(tokens: set[str]) -> int:
    return sum(len(tokens & words) for words in _TOPIC_WORDS.values())


def vyber_wikimedia_fakt(payload: object, seen_keys: set[str], rng: Random) -> DailyFact | None:
    """Return one safe, source-linked fact, or ``None`` when none is suitable."""
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        return None

    candidates: list[DailyFact] = []
    for event in payload["events"]:
        if not isinstance(event, dict):
            continue
        year = event.get("year")
        text = _normalized_text(event.get("text"))
        pages = event.get("pages")
        if (
            isinstance(year, bool)
            or not isinstance(year, int)
            or text is None
            or not isinstance(pages, list)
        ):
            continue

        text_tokens = _tokens(text)
        if _is_dark(text_tokens):
            continue
        score = _score(text_tokens)

        for page in pages:
            if not isinstance(page, dict) or not isinstance(page.get("title"), str):
                continue
            source_url = _source_url(page)
            title_tokens = _tokens(page["title"])
            overlap = text_tokens & title_tokens
            substantive_overlap = {
                token for token in overlap if len(token) >= 4 and token not in _STOPWORDS
            }
            if source_url is None or not substantive_overlap:
                continue
            key = _fact_key(year, text, source_url)
            if key in seen_keys:
                continue
            fact = DailyFact(key, year, text, source_url, score)
            try:
                formatuj_fakt(fact)
            except ValueError:
                continue
            candidates.append(fact)
            break

    if not candidates:
        return None
    max_score = max(fact.score for fact in candidates)
    return rng.choice([fact for fact in candidates if fact.score == max_score])
