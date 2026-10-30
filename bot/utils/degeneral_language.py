"""Bounded, stateless language selection for Degeneral's four lexicons.

This deliberately conservative heuristic returns ``None`` for uncertain text.
It does not infer Czech from accents shared with Slovak, and never needs an AI
request, user profile, network access, or a process-wide conversation cache.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

_LANGUAGES = ("cs", "en", "pl", "sk")
_MAX_MESSAGE_CHARACTERS = 8000
_MAX_HISTORY_MESSAGES = 8
_MAX_HISTORY_CHARACTERS = 1200
_CODE = re.compile(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)|``.*?(?:``|\Z)|`[^`\n]*(?:`|\Z)", re.DOTALL)
_URL = re.compile(
    r"\b[a-z][a-z0-9+.-]*://[^\s<>]+" r"|\b(?:[\w-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#][^\s<>]*)?",
    re.IGNORECASE,
)
_MENTION = re.compile(r"<(?:@!?|@&|#)\d+>|(?<!\w)@[^\s<>]+|<a?:\w+:\d+>")
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_UNIQUE_ACCENTS = {"cs": frozenset("řěů"), "sk": frozenset("ľĺŕôä"), "pl": frozenset("ąćęłńśźż")}

# Distinctive words carry more weight than shared function words. Each word
# contributes once, so repeating a catchphrase cannot manufacture confidence.
_WORD_GROUPS = {
    "cs": (
        (
            3.0,
            "jsem jsi jsme jste nevim neni tady ted tohle tenhle tahle proc diky dekuji dekuju "
            "muzu muzes muzete chci chtel chtela rict rekl rekla potrebuji potrebuju pocitacem "
            "pocitac cesky cestina ceska porad nekdo neco protoze kdyz kde ktery kterou "
            "vysvetli vysvetleni nejde delam delas dneska jdu",
        ),
        (1.5, "jak kdy vim mas mate uplne dobre taky jeste jen muj moje tvoje uz takhle"),
        (0.4, "je se si mi to a v na s do mam doma pomoc prosim ahoj cau bez veta"),
    ),
    "en": (
        (
            3.0,
            "hello thanks thank why what where when which because need explain english "
            "please computer problem issue working works does doesn cannot could would "
            "should want think know today tomorrow someone something",
        ),
        (
            1.5,
            "the this that these those is are am was were have has with from your you my can "
            "help how will not just now then here there really very some about",
        ),
        (0.4, "i a to in it and for of me we us"),
    ),
    "pl": (
        (
            3.0,
            "jest jestem jestes jestesmy jestescie czy dlaczego dzieki dziekuje prosze "
            "mozesz moge wiem wiadomosc zwykla polska polski polskich znakow bledem robic "
            "chce chcial chcecie teraz tutaj jakos ktory ktora poniewaz potrzebuje "
            "wyjasnij wyjasnienie dzisiaj jutro gdzie cos ktos czesc masz",
        ),
        (1.5, "nie sie jak tym ten tego moja moje twoje twoja dobrze tak bardzo tylko pomoc"),
        (0.4, "to a i w z na mi do bez mam"),
    ),
    "sk": (
        (
            3.0,
            "som sme ste neviem nie dakujem mozem mozes mozete chcem chcel chcela "
            "povedat povedz preco teraz potrebujem pocitacom pocitac slovensky slovencina "
            "slovenska lubim vysvetli vysvetlenie niekto nieco pretoze ked ktory ktoru "
            "robim robis nejde idem",
        ),
        (
            1.5,
            "ako sa kde viem mas mate uplne dobre tiez este len moj moje tvoje uz stale "
            "toto tu domov ist ta",
        ),
        (0.4, "je si mi to a v na s do mam doma pomoc prosim ahoj cau bez veta tym"),
    ),
}
_WORD_WEIGHTS = {
    language: {word: weight for weight, words in groups for word in words.split()}
    for language, groups in _WORD_GROUPS.items()
}
_REQUEST_NAMES = {
    "cs": "cs cz cesky cestina cestine czech czesku",
    "en": "en anglicky anglictina anglictine angielsku angielski english",
    "pl": "pl polsky polstina polstine polsku polski polskim polish",
    "sk": "sk slovensky slovencina slovencine slovak slowacku",
}
_REQUEST_TARGETS = {
    name: language for language, names in _REQUEST_NAMES.items() for name in names.split()
}
_REQUEST_LANGUAGE = "|".join(sorted(_REQUEST_TARGETS, key=len, reverse=True))
_REQUEST = re.compile(
    r"\b(?:answer|reply|respond|write|speak|switch|change|use|odpovez|odpovidej|odpovedaj|odpovedz"
    r"|odpoved|odpovedet|odpovedat"
    r"|pis|piste|napis|mluv|mluvte|hovor|komunikuj|odpowiedz|odpowiadaj|odpisz|pisz|rozmawiaj)"
    r"(?:\s+(?:to|me|please|only|just|back|now|language|mi|mne|prosim|prosze|len|jen"
    r"|pouze|iba|uz|teraz|ted|dalej|v|ve|po|in|do|na))*\s+"
    rf"(?P<language>{_REQUEST_LANGUAGE})\b"
)
_SHORT_REQUEST = re.compile(
    r"^\s*(?:(?:please|prosim|prosze)\s+)?(?:(?:po|in|v|ve)\s+)?"
    rf"(?P<language>{_REQUEST_LANGUAGE})"
    r"(?:\s*[,;:]?\s+(?:please|prosim|prosze))?[.!?\s]*$"
)


def normalize_degeneral_language(code: str | None) -> str | None:
    """Return a supported primary language code, mapping the lexicon's cz to cs."""
    if code is None:
        return None
    primary = code.strip().casefold().replace("_", "-").split("-", 1)[0]
    if primary == "cz":
        return "cs"
    return primary if primary in _LANGUAGES else None


def _conversation_text(text: str) -> str:
    bounded = unicodedata.normalize("NFC", text[:_MAX_MESSAGE_CHARACTERS]).casefold()
    without_code = _CODE.sub(" ", bounded)
    return _MENTION.sub(" ", _URL.sub(" ", without_code))


def _ascii_text(text: str) -> str:
    return "".join(
        character
        for character in unicodedata.normalize("NFKD", text.replace("ł", "l"))
        if not unicodedata.combining(character)
    )


def detect_degeneral_language(text: str) -> str | None:
    """Identify cs/en/pl/sk only when bounded conversational text is confident.

    URLs, Discord/user mentions and code do not vote. Unknown languages and
    shared short replies such as ``ahoj``, ``no`` or ``lol`` remain uncertain.
    In mixed text the strongest language wins only with a meaningful margin.
    """
    cleaned = _conversation_text(text)
    words = set(_WORD.findall(_ascii_text(cleaned)))
    if sum(map(len, words)) < 3:
        return None
    scores = {
        language: sum(weights.get(word, 0.0) for word in words)
        for language, weights in _WORD_WEIGHTS.items()
    }
    characters = set(cleaned)
    for language, accents in _UNIQUE_ACCENTS.items():
        scores[language] += min(2, len(characters & accents)) * 3.2
    ranked = sorted(scores, key=lambda language: scores[language], reverse=True)
    winner, runner_up = ranked[:2]
    winning_score, next_score = scores[winner], scores[runner_up]
    if winning_score < 3.0 or winning_score - next_score < 1.8:
        return None
    if winning_score < next_score * 1.25:
        return None
    return winner


def _requested_language(text: str) -> str | None:
    cleaned = _ascii_text(_conversation_text(text))
    requests = list(_REQUEST.finditer(cleaned))
    if requests:
        return _REQUEST_TARGETS[requests[-1]["language"]]
    short_request = _SHORT_REQUEST.fullmatch(cleaned)
    return _REQUEST_TARGETS[short_request["language"]] if short_request else None


def resolve_degeneral_language(
    text: str,
    *,
    conversation_context: Sequence[str] = (),
    prior_language: str | None = None,
    default: str = "cs",
) -> str:
    """Choose request, confident current text, recent context, prior, then default.

    Context must be supplied by the caller for the current conversation only.
    At most the final eight messages, with 1200 characters each, are inspected.
    No content or language is retained between calls. An unsupported default
    falls back to Czech; returned codes are always canonical cs/en/pl/sk.
    """
    current = _requested_language(text) or detect_degeneral_language(text)
    if current is not None:
        return current
    for previous in reversed(conversation_context[-_MAX_HISTORY_MESSAGES:]):
        language = detect_degeneral_language(previous[:_MAX_HISTORY_CHARACTERS])
        if language is not None:
            return language
    return (
        normalize_degeneral_language(prior_language)
        or normalize_degeneral_language(default)
        or "cs"
    )
