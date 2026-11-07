"""Knowledge base articles from Markdown files in ``kb/``. Pure parsing.

Format of one file::

    # Main title
    url: https://example.org        (optional, any of these meta lines)
    tags: edison, zápis, předměty

    Intro text …

    ## Section title
    Section text …

Every ``##`` section becomes its own article ("Main title - Section title"),
so search returns the relevant part instead of the beginning of a long page.
Text before the first ``##`` is an article titled just "Main title".
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

SOURCE_PREFIX = "file:"
_META = re.compile(r"^(url|tags|category)\s*:\s*(.+)$", re.IGNORECASE)
_WORD = re.compile(r"[^\W_]{3,}", re.UNICODE)
MAX_BODY_CHARS = 6000
_STOPWORDS = frozenset(
    [
        "jak",
        "jaký",
        "jaká",
        "jaké",
        "jako",
        "kde",
        "kdy",
        "kdo",
        "proč",
        "pro",
        "ale",
        "nebo",
        "jsem",
        "jsi",
        "mám",
        "máš",
        "něco",
        "nějak",
        "nějaký",
        "prosím",
        "tady",
        "tam",
        "ten",
        "tak",
        "také",
        "taky",
        "jde",
        "musím",
        "můžu",
        "může",
        "the",
        "and",
        "how",
        "what",
        "where",
        "when",
        "who",
        "why",
        "can",
        "you",
    ]
)


@dataclass(frozen=True)
class KBDoc:
    title: str
    body: str
    source: str
    url: str | None = None
    tags: list[str] = field(default_factory=list)


def parse_markdown(text: str, source: str) -> list[KBDoc]:
    lines = (text or "").replace("\r\n", "\n").split("\n")
    title = ""
    url: str | None = None
    tags: list[str] = []
    sections: list[tuple[str, list[str]]] = [("", [])]
    in_header = True
    for line in lines:
        stripped = line.strip()
        if not title and stripped.startswith("# "):
            title = stripped[2:].strip()
            continue
        if in_header:
            meta = _META.match(stripped)
            if meta:
                key, value = meta.group(1).lower(), meta.group(2).strip()
                if key == "url":
                    url = value
                elif key == "tags":
                    tags = [t.strip() for t in value.split(",") if t.strip()]
                continue
            if stripped:
                in_header = False
        if stripped.startswith("## "):
            sections.append((stripped[3:].strip(), []))
            in_header = False
            continue
        sections[-1][1].append(line)

    title = title or Path(source).stem
    docs: list[KBDoc] = []
    for heading, body_lines in sections:
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        doc_title = f"{title} - {heading}" if heading else title
        docs.append(
            KBDoc(
                title=doc_title[:200],
                body=body[:MAX_BODY_CHARS],
                source=SOURCE_PREFIX + source,
                url=url,
                tags=list(tags),
            )
        )
    return docs


def load_directory(directory: str | Path) -> list[KBDoc]:
    root = Path(directory)
    if not root.is_dir():
        return []
    docs: list[KBDoc] = []
    for path in sorted(root.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        docs.extend(parse_markdown(path.read_text(encoding="utf-8"), path.name))
    return docs


def or_tsquery(text: str, limit: int = 12) -> str:
    """Safe OR tsquery from free text.

    The old ``regexp_replace(q, '\\s+', ' & ')`` required every word to match
    and raised a syntax error on ``?``, ``:`` or ``!`` — so natural questions
    either found nothing or failed silently.
    """
    # Crude Czech stemming: drop the last two letters and prefix-match, so
    # "zápočet" also finds "zápočtu" and "zkouška" finds "zkoušky".
    tokens = [w.lower() for w in _WORD.findall(text or "") if w.lower() not in _STOPWORDS]
    stems = (w if len(w) <= 4 else w[: max(4, len(w) - 2)] for w in tokens)
    words = list(dict.fromkeys(s.lower() for s in stems))[:limit]
    return " | ".join(f"{w}:*" for w in words)
