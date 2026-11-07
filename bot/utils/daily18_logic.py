# bot/utils/daily18_logic.py
#
# Pure logic for the daily posts in the 18+ channels. No network, no Discord,
# no database — everything here can be tested, and it is.
#
# The most important thing in this file is `je_zakazany`. The rest is minor
# scheduling and deduplication; this alone decides whether the bot posts
# something to a university server that must never appear there, not even by mistake.
#
# Why filtering happens after the download and not in the query
# --------------------------------------------------------------
# Danbooru allows anonymous users **two tags per query** (verified 2026-08-03,
# a three-tag query returns nothing). Excluding the whole blocklist via the URL is
# therefore impossible even in theory. The response does carry the full `tag_string`,
# so filtering happens here — which is better regardless of that limit: the list
# lives in versioned code, not in a URL someone might accidentally truncate, and it
# applies equally to all sources.
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime

# --------------------------------------------------------------------------- #
# Forbidden content
# --------------------------------------------------------------------------- #

#: Tags that cause a post to be dropped without further inspection.
#:
#: The first group is legal, not a matter of taste. Booru sources including Danbooru
#: host drawn content tagged `loli`/`shota`, and **in the Czech Republic even drawn
#: child pornography falls under §192 of the Criminal Code** — unlike Japan or parts
#: of the USA, where those sites and the guides for them come from. Without this
#: filter an automated poster would sooner or later send such an image, and to a
#: server that is tied to VŠB via SSO.
#:
#: The second group is atrocities and the third is taste. Those can be adjusted
#: freely; the first one cannot.
ZAKAZANE_TAGY = frozenset(
    {
        # --- legal: do not touch ---
        "loli",
        "lolicon",
        "loli_dominance",
        "shota",
        "shotacon",
        "toddlercon",
        "child",
        "infant",
        "baby",
        "preteen",
        "underage",
        "age_regression",
        "aged_down",
        "young_child",
        "young",
        "toddler",
        "kindergarten",
        "elementary_school",
        "elementary_school_student",
        # --- atrocities ---
        "bestiality",
        "zoophilia",
        "necrophilia",
        "guro",
        "gore",
        "snuff",
        "amputee",
        "cannibalism",
        # --- taste, feel free to adjust ---
        "scat",
        "coprophagia",
        "vomit",
        "emetophilia",
        "urination",
        "watersports",
    }
)

#: Roots that a forbidden tag starts with.
#:
#: An exact match against the set above is not enough — tags are compound
#: (`loli_dominance`, `shotacon`, `aged_down_female`) and it would miss those forms.
#: Searching for the root as a substring anywhere is too much, though: **`hololive`
#: contains `loli`**, and since it is one of the most common tags of all, a probe on
#: 300 real posts (2026-08-03) dropped 17 of them because of it.
#:
#: The right answer is in between: a tag is forbidden when **the whole tag or one of
#: its underscore-separated parts starts with** one of these roots. Booru tags are
#: words joined by underscores, so "starts with" matches how they are formed.
#:
#:   shotacon        → part "shotacon" starts with "shota"    → forbidden
#:   loli_dominance  → part "loli"                            → forbidden
#:   aged_down_face  → whole tag starts with "aged_down"      → forbidden
#:   hololive        → part "hololive" does not start "loli"  → passes
#:   lollipop        → "loll" ≠ "loli"                        → passes
ZAKAZANE_KORENY = (
    "loli",
    "shota",
    "toddler",
    "aged_down",
    "underage",
    "preteen",
    "guro",
    "bestial",
    "zoophil",
    "necrophil",
    "snuff",
    "scat",
)


def _tokeny(tag_string: str) -> list[str]:
    """Split a tag string into individual tags. Booru sources separate them by spaces."""
    return [t for t in re.split(r"[\s,]+", (tag_string or "").lower()) if t]


def je_zakazany_tag(tag: str) -> str | None:
    """Return the matching shared hard-block reason for one tag-like value.

    The canonical form accepts both booru underscores and RedGIFs' human
    readable tags while keeping the original collection as the single source
    of legal and extreme-content rules.
    """
    normalized = unicodedata.normalize("NFKC", str(tag or "")).casefold().strip()
    normalized = re.sub(r"[\s,/_()\[\]{}<>-]+", "_", normalized).strip("_")
    return _tag_je_zakazany(normalized)


def _tag_je_zakazany(tag: str) -> str | None:
    """The root the tag (or one of its parts) starts with, or ``None``."""
    if tag in ZAKAZANE_TAGY:
        return tag
    # Parentheses are separators too — Danbooru puts forms like `kuri_(neko_shota_ten)`
    # into artist names, and without this "shota" inside the parentheses would slip through.
    casti = [tag, *re.split(r"[_()]+", tag)]
    for cast in casti:
        for koren in ZAKAZANE_KORENY:
            if cast.startswith(koren):
                return f"{tag} (začíná na {koren!r})"
    return None


def je_zakazany(tag_string: str) -> str | None:
    """Return the tag that causes the post to be dropped, or ``None``.

    It returns a reason rather than just a ``bool`` on purpose: the reason goes to
    the log, so on a false positive you can see which tag matched instead of
    guessing why nothing was posted today.

    Empty input is **forbidden**. A post without tags is a post we know nothing
    about, and for this kind of content "don't know" means "no".
    """
    tokeny = _tokeny(tag_string)
    if not tokeny:
        return "žádné tagy (o obsahu nic nevíme)"

    for tag in tokeny:
        duvod = _tag_je_zakazany(tag)
        if duvod:
            return duvod
    return None


#: Tags that identify a catgirl. The "Kočkoholka dne" (catgirl of the day) must have
#: at least one of them — the booru query (`cat_girl` / `nekomimi`) alone is not
#: enough because tagging tends to be imprecise. Danbooru uses `cat_girl`, Konachan
#: and yande.re use `nekomimi`; the others are shared.
KOCKOHOLKA_TAGY = frozenset({"cat_girl", "cat_ears", "nekomimi", "cat_tail", "animal_ear_fluff"})


def je_kockoholka(tag_string: str) -> bool:
    """Does the post have at least one tag indicating cat ears/tail?"""
    return bool(KOCKOHOLKA_TAGY.intersection(_tokeny(tag_string)))


def je_pouzitelny(
    *,
    tag_string: str,
    rating: str | None,
    file_url: str | None,
    banned: bool = False,
    deleted: bool = False,
    vyzaduj_kockoholku: bool = False,
) -> str | None:
    """Overall assessment of a single post. ``None`` = may be posted.

    Besides tags it also checks what the booru sources report themselves: deleted
    and banned posts are still returned by the API, just without a usable file —
    and `banned` is typically set on exactly what moderation took down as problematic.

    A missing rating is **rejected**: we know nothing about a post without a rating.
    """
    if banned:
        return "příspěvek je na zdroji zabanovaný"
    if deleted:
        return "příspěvek je na zdroji smazaný"
    if not file_url:
        return "chybí soubor"
    if not str(file_url).lower().startswith("https://"):
        return "soubor není přes https"
    if rating is None or str(rating).lower() not in {"e", "explicit", "q", "questionable"}:
        return f"nečekaný rating {rating!r}"
    zakazany = je_zakazany(tag_string)
    if zakazany is not None:
        return zakazany
    if vyzaduj_kockoholku and not je_kockoholka(tag_string):
        return "chybí kočkoholčí tag"
    return None


# --------------------------------------------------------------------------- #
# Scheduling
# --------------------------------------------------------------------------- #


def ma_se_poslat(
    *,
    ted: datetime,
    hodina: int,
    posledni: date | None,
) -> bool:
    """Is it time for today's post?

    The decision is based on the **date of the last post**, not on elapsed time.
    Counting "24 hours since last time" would let every restart or delay accumulate
    into the next day, and the post would drift a bit later every day. This way it
    goes out on the first run after the given hour, and if the bot was down for half
    a day it catches up immediately — but exactly once.
    """
    if ted.hour < hodina:
        return False
    return posledni != ted.date()


def dedup_klic(zdroj: str, ident: str | int) -> str:
    """Key for remembering what has already been posted.

    The source prefix is there because IDs overlap between sites — Danbooru and
    Konachan both have a post number 12345, and without the prefix one would block
    the other.
    """
    return f"{zdroj}:{ident}"


# --------------------------------------------------------------------------- #
# Fun fact under the post
# --------------------------------------------------------------------------- #

#: Topics that do not fit a fun channel.
#:
#: The "fun facts" API also returns things like "98% of murders and rapes are
#: committed by a close family member" — next to funny porn that is tasteless or even
#: offensive (and exactly this came up in the first live test on 2026-08-03). The
#: fact is decoration, so if one misses, another is tried; dropping nine out of ten
#: costs nothing.
#:
#: Two groups, because one rule is not enough for both. The words below are short
#: and hide inside harmless words — `dead` in `deadline`, `war` in `warm`, `kill`
#: in `skill`. They are matched as a **whole word**.
POCHMURNA_SLOVA = frozenset(
    {
        "kill",
        "kills",
        "killed",
        "killing",
        "killer",
        "killers",
        "dead",
        "death",
        "deaths",
        "die",
        "died",
        "dies",
        "dying",
        "war",
        "wars",
        "warfare",
        "abuse",
        "abused",
        "abusive",
        "assault",
        "assaulted",
        "victim",
        "victims",
        "disease",
        "diseases",
        "corpse",
        "corpses",
        "bomb",
        "bombs",
        "bombing",
    }
)

#: These, by contrast, are unambiguous — nothing harmless starts with them, so a
#: match at the start of a word is enough, and it also covers plurals and derivatives.
POCHMURNE_PREFIXY = (
    "murder",
    "rape",
    "rapist",
    "suicid",
    "genocid",
    "holocaust",
    "massacr",
    "tortur",
    "terroris",
    "cancer",
    "starvation",
    "execution",
    "drown",
    "slaver",
    "nazi",
    "pedophil",
    "molest",
)


def je_fakt_vhodny(text: str) -> bool:
    """Is this fun fact suitable for a fun post?

    Matching is done in English because the filter runs **before** translation — at
    that point the text is still in the original, and filtering the translation would
    add another way to miss.
    """
    if not text or not text.strip():
        return False
    slova = [w for w in re.split(r"[^a-z]+", text.lower()) if w]
    for slovo in slova:
        if slovo in POCHMURNA_SLOVA:
            return False
        for prefix in POCHMURNE_PREFIXY:
            if slovo.startswith(prefix):
                return False
    return True
