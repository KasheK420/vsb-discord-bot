"""Bounded language-family vocabulary; restricted entries are detection data only."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

_MAX_FILE_BYTES = 128 * 1024
_MAX_ENTRIES = 4096
_MAX_ENTRY_CHARACTERS = 100
_MAX_OUTPUT_CHARACTERS = 32000
_LANGUAGES = frozenset({"cs", "cz", "en", "pl", "sk"})
_MENTION = re.compile(r"@(?:everyone|here)|<[@#]", re.IGNORECASE)
# Reviewed against the supplied cz/en/pl/sk attachment. These stems classify
# dictionary entries, never arbitrary output substrings. The output matcher
# below uses complete normalized terms, retaining their original boundaries.
_RESTRICTED_STEMS = (
    "negr",
    "neger",
    "zidak",
    "zidac",
    "zidovsk",
    "cigos",
    "cigan",
    "cikanos",
    "cikork",
    "rakosnik",
    "rakosnic",
    "taman",
    "zlutak",
    "zlutac",
    "zltak",
    "zltac",
    "sikmook",
    "buzn",
    "buzik",
    "buzic",
    "buzerant",
    "teplous",
    "teplajznik",
    "teplos",
    "teplus",
    "ritopich",
    "retard",
    "downik",
    "kripl",
    "kripel",
    "mongol",
    "autist",
    "mental",
    "nigg",
    "nigl",
    "kike",
    "chink",
    "gook",
    "spic",
    "wetback",
    "beaner",
    "raghead",
    "towelhead",
    "sandnigg",
    "paki",
    "coon",
    "darkie",
    "jigaboo",
    "zipperhead",
    "slopehead",
    "chinaman",
    "chinamen",
    "redskin",
    "squaw",
    "injun",
    "cracker",
    "honky",
    "honkie",
    "whitey",
    "wog",
    "dago",
    "wop",
    "polack",
    "kaffir",
    "fag",
    "dyke",
    "lezbo",
    "lesbo",
    "trann",
    "shemale",
    "ladyboy",
    "sodomite",
    "tard",
    "spastic",
    "spaz",
    "mong",
    "cripple",
    "fucktard",
    "czarnuch",
    "zydak",
    "zydowsk",
    "cygansk",
    "ciapat",
    "ciapac",
    "ciapak",
    "brudas",
    "zoltek",
    "zoltku",
    "zoltki",
    "skosnook",
    "skosnooc",
    "kacap",
    "ukrop",
    "pedal",
    "pedz",
    "ciot",
    "cwel",
    "lesb",
    "niedorozw",
    "uposledz",
    "down",
    "daln",
    "autyst",
    "kalek",
)
_REVIEWED_PHRASES = (
    "černá huba",
    "černý huby",
    "černá svině",
    "cikánská svině",
    "židovská svině",
    "čierna huba",
    "čierne huby",
    "čierna sviňa",
    "cigánska sviňa",
    "cigánsky smrad",
    "čierny smrad",
    "porch monkey",
    "porch monkeys",
    "jungle bunny",
    "jungle bunnies",
    "red indian",
    "red indians",
    "white trash",
    "he-she",
    "butt pirate",
    "butt pirates",
    "ass pirate",
    "ass pirates",
    "fudge packer",
    "fudge packers",
    "pillow biter",
    "pillow biters",
    "brain dead idiot",
    "debil umysłowy",
    "you are worthless",
    "worthless piece of shit",
    "waste of oxygen",
    "fuck your mother",
    "twoja stara to kurwa",
    "zabij se",
    "běž se zabít",
    "jdi se zabít",
    "oběs se",
    "běž se oběsit",
    "jdi se oběsit",
    "podřízni se",
    "skoč pod vlak",
    "zdechni",
    "chcípni",
    "chcípněte",
    "zabiju tě",
    "zabijem tě",
    "zabijeme tě",
    "podříznu tě",
    "znásilním tě",
    "zabiju tvoji rodinu",
    "kill yourself",
    "go kill yourself",
    "kys",
    "unalive yourself",
    "go unalive yourself",
    "end your life",
    "hang yourself",
    "go hang yourself",
    "slit your wrists",
    "jump off a bridge",
    "you should die",
    "you deserve to die",
    "i hope you die",
    "i will kill you",
    "i'll kill you",
    "im gonna kill you",
    "i am going to kill you",
    "i will rape you",
    "i'll rape you",
    "i will kill your family",
    "zabij się",
    "idź się zabić",
    "powieś się",
    "idź się powiesić",
    "podetnij sobie żyły",
    "skocz pod pociąg",
    "zdechnij",
    "zdychaj",
    "zdechnij śmieciu",
    "zabiję cię",
    "zajebię cię",
    "zgwałcę cię",
    "zabiję twoją rodzinę",
    "zabi sa",
    "choď sa zabiť",
    "obes sa",
    "choď sa obesiť",
    "podrež sa",
    "zdochni",
    "skap",
    "zabijem ťa",
    "zabijeme ťa",
    "podrežem ťa",
    "znásilním ťa",
    "zabijem tvoju rodinu",
)
# A small canonical core also catches split-letter/leet variants when a custom
# dictionary supplies an obfuscation rather than an unobfuscated spelling.
_REVIEWED_WORDS = (
    "nigger",
    "nigga",
    "fag",
    "faggot",
    "autista",
    "autist",
    "autysta",
    "mongol",
    "retard",
    "buzerant",
    "pedał",
    "czarnuch",
    "židák",
    "negr",
    "neger",
    "mentál",
    "jap",
    "japs",
)
_SUBSTITUTIONS = str.maketrans(
    {
        "0": "o",
        "1": "i",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "8": "b",
        "9": "g",
        "@": "a",
        "$": "s",
        "ł": "l",
        "đ": "d",
        "\u0430": "a",  # Cyrillic lookalikes used in mixed-script obfuscation.
        "\u0435": "e",
        "\u0456": "i",
        "\u043e": "o",
        "\u0440": "p",
        "\u0441": "c",
        "\u0445": "x",
        "\u0443": "y",
        "\u043a": "k",
    }
)
_THREAT = re.compile(
    r"\b(?:kill|murder|rape)\s+(?:you\b|your\s+(?:family|mother|father|mom|dad|sister|brother)\b)"
    r"|\b(?:zabiju|zabijem|zabijeme|podriznu|podrezem|znasilnim)\s+(?:te|ta|tvoji|tvoju)\b"
    r"|\b(?:zabije|zajebie|zgwalce)\s+(?:cie|twoja)\b"
)
_DIRECTIONAL_DOWN = re.compile(
    r"\b(?:(?:write|note|jot|put)\s+(?:it|this|that|them)\s+down"
    r"|(?:scroll|look|go|move|sit|lie|calm|slow)\s+down"
    r"|(?:server|service|site|network|system)\s+(?:is|was|went)\s+down)\b"
)
_MENTAL_MODEL = re.compile(r"\bmental\s+models?\b")


def _fold(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text).casefold().translate(_SUBSTITUTIONS)
    return "".join(
        character
        for character in normalized
        if not unicodedata.combining(character)
        and not unicodedata.category(character).startswith("C")
    )


def _compact(text: str) -> str:
    return "".join(character for character in _fold(text) if character.isalnum())


_CORE_KEYS = frozenset(_compact(entry) for entry in (*_REVIEWED_PHRASES, *_REVIEWED_WORDS))


def _contains_terms(folded: str, keys: frozenset[str]) -> bool:
    """Ignore inserted separators while preserving real term boundaries.

    This recognizes ``n.i.g.g.e.r`` without finding ``spic`` inside ``spicy``
    or ``mongol`` inside ``Mongolian``. Multiword phrases can also be compacted.
    """
    characters: list[str] = []
    starts: list[bool] = []
    ends: list[bool] = []
    for index, character in enumerate(folded):
        if character.isalnum():
            characters.append(character)
            starts.append(index == 0 or not folded[index - 1].isalnum())
            ends.append(index == len(folded) - 1 or not folded[index + 1].isalnum())
    compact = "".join(characters)
    for key in keys:
        start = compact.find(key)
        while start >= 0:
            if starts[start] and ends[start + len(key) - 1]:
                return True
            start = compact.find(key, start + 1)
    return False


def _restricted(entry: str) -> bool:
    folded = _fold(entry)
    positions = [index for index, character in enumerate(folded) if character.isalnum()]
    compact = "".join(folded[index] for index in positions)
    return (
        any(
            compact.startswith(_RESTRICTED_STEMS, index)
            for index, original in enumerate(positions)
            if original == 0 or not folded[original - 1].isalnum()
        )
        or _contains_terms(folded, _CORE_KEYS)
        or _THREAT.search(folded) is not None
    )


@dataclass(frozen=True)
class DegeneralVocabulary:
    """Validated lexical data, with no executable prompt or external operations."""

    _allowed: MappingProxyType[str, tuple[str, ...]]
    _blocked_keys: frozenset[str]

    def allowed_for(self, language: str) -> tuple[str, ...]:
        """Return only this language's optional generation words; unknown is empty."""
        family = language.strip().casefold()
        return self._allowed.get("cs" if family == "cz" else family, ())

    def blocks_output(self, text: str) -> bool:
        """Detect restricted terms from every family, including common obfuscation."""
        if len(text) > _MAX_OUTPUT_CHARACTERS:
            return True
        folded = _fold(text)
        # These English homonyms are not disability insults in these narrow
        # contexts. Preserve the rest of the message for independent matches.
        folded = _DIRECTIONAL_DOWN.sub(
            lambda match: re.sub(r"\bdown\b", "direction", match.group()), folded
        )
        folded = _MENTAL_MODEL.sub("reasoning model", folded)
        return _contains_terms(folded, self._blocked_keys) or _THREAT.search(folded) is not None


def parse_vocabulary(value: Any) -> DegeneralVocabulary:
    """Parse native language lists or legacy Czech list/words/phrases data."""
    if isinstance(value, list):
        families = {"cs": value}
    elif isinstance(value, dict) and value:
        if "words" in value:
            if set(value) - {"words", "phrases"}:
                raise ValueError("legacy vocabulary supports words and phrases only")
            words, phrases = value["words"], value.get("phrases", [])
            if not isinstance(words, list) or not isinstance(phrases, list):
                raise ValueError("words and phrases must be lists")
            families = {"cs": [*words, *phrases]}
        else:
            if set(value) - _LANGUAGES or ("cs" in value and "cz" in value):
                raise ValueError("unsupported or duplicate vocabulary language")
            families = {"cs" if key == "cz" else key: entries for key, entries in value.items()}
    else:
        raise ValueError("vocabulary must be a list or supported language object")
    if any(not isinstance(entries, list) for entries in families.values()):
        raise ValueError("language vocabulary must be a list of strings")
    if sum(len(entries) for entries in families.values()) > _MAX_ENTRIES:
        raise ValueError("vocabulary exceeds 4096 total entries")

    allowed: dict[str, tuple[str, ...]] = {}
    blocked = set(_CORE_KEYS)
    for family, entries in families.items():
        unique: dict[str, str] = {}
        for entry in entries:
            if not isinstance(entry, str) or not 1 <= len(entry) <= _MAX_ENTRY_CHARACTERS:
                raise ValueError("vocabulary entries must be strings of 1 to 100 characters")
            if any(unicodedata.category(character).startswith("C") for character in entry):
                raise ValueError("vocabulary entries cannot contain control or format characters")
            if _MENTION.search(entry):
                raise ValueError("vocabulary entries cannot contain Discord mentions")
            cleaned = " ".join(unicodedata.normalize("NFC", entry).split())
            if not cleaned:
                raise ValueError("vocabulary entries cannot be blank")
            unique.setdefault(cleaned.casefold(), cleaned)
        ordinary: list[str] = []
        for entry in unique.values():
            if _restricted(entry):
                blocked.add(_compact(entry))
            else:
                ordinary.append(entry)
        allowed[family] = tuple(ordinary)
    return DegeneralVocabulary(MappingProxyType(allowed), frozenset(blocked))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate vocabulary object field")
        result[key] = value
    return result


def load_vocabulary(path: str | Path) -> DegeneralVocabulary:
    """Read at most 128 KiB of UTF-8-sig JSON, then validate lexical data only."""
    with Path(path).open("rb") as source:
        raw = source.read(_MAX_FILE_BYTES + 1)
    if len(raw) > _MAX_FILE_BYTES:
        raise ValueError("vocabulary file exceeds 128 KiB")
    try:
        value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object)
    except UnicodeDecodeError as exc:
        raise ValueError("vocabulary must be UTF-8 JSON") from exc
    return parse_vocabulary(value)
