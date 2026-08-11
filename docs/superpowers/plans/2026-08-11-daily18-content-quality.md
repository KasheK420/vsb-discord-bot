# Daily18 Content Quality Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `Holka dne`, `Kluk dne`, and `Sranda dne` select only feed-matching, safe RedGIFs media and attach complete Czech Wikimedia facts with a concrete source link.

**Architecture:** Put all RedGIFs policy and Wikimedia fact decisions into two small pure modules. Keep HTTP in `Daily18Service`, persistence in `Daily18Queries`, and Discord lifecycle/locking in `Daily18Cog`; only the cog may combine those layers and send a message.

**Tech Stack:** Python 3.11–3.12, discord.py 2.3, aiohttp 3.9, asyncpg 0.29, PostgreSQL, pytest 9, pytest-asyncio, Ruff, Black, isort, mypy.

## Global Constraints

- Do not change the `anime`/Hentai media source, booru tags, booru filtering, or image rendering path.
- RedGIFs production queries are exactly: girl `Solo Female`, `Natural Tits`, `MILF`, `Boobs`; boy `Solo Male`, `Male Masturbation`, `Twink`, `Jerk Off`; fun `r/NSFWFunny`, `Funny Porn`.
- Every RedGIFs result must be `verified`, `published`, tagged, HTTPS-backed, feed-matching, globally unseen, and free of legal, age-ambiguous, consent-risk, and extreme tags.
- Never fall back to generic RedGIFs trending, `Cute`, `Babe`, `Girlfriend`, `Muscle`, `Male`, `Gay`, `Funny`, or `Silly`.
- Facts come only from Czech Wikimedia On This Day; no Useless Facts fallback, AI translation, or string slicing.
- A displayed fact must be complete, fit the Discord field limit, and include a concrete HTTPS `cs.wikipedia.org/wiki/` link plus visible Wikipedia attribution.
- A failed Discord send must not increment order or consume media/fact dedup keys.
- Tests must mock RedGIFs, Wikimedia, Discord, and PostgreSQL. Unit tests never call live services.
- Never print or commit tokens, `.env` values, explicit downloaded media, or private production configuration.
- Keep the 08:00 schedule, channel IDs, GIF conversion, NSFW channel gate, and unrelated bot behavior unchanged.

---

## File Structure

- Create `bot/utils/daily18_redgifs.py`: immutable policies, tag normalization, safety decisions, candidate scoring, weighted rule ordering, typed media/diagnostics.
- Create `bot/utils/daily18_facts.py`: Wikimedia payload parsing, relevance/safety scoring, dedup key, complete Discord field formatting.
- Modify `bot/services/daily18_service.py`: RedGIFs pagination and Wikimedia HTTP only; remove Useless Facts/AI translation.
- Modify `bot/database/queries/daily18_queries.py`: global seen lookup, read-only next order, and one post-success transaction.
- Modify `bot/cogs/daily18_cog.py`: per-feed locks, side-effect-free payload building, post-success DB write, critical stop on commit failure, preview/status UX.
- Create `tests/test_daily18_redgifs.py`: exhaustive pure RedGIFs policy tests.
- Create `tests/test_daily18_facts.py`: exhaustive pure Wikimedia fact tests.
- Create `tests/test_daily18_queries.py`: fake-pool tests for SQL ordering/transaction semantics.
- Modify `tests/test_daily18_service.py`: mocked RedGIFs/Wikimedia transport tests.
- Modify `tests/test_daily18_cog.py`: send ordering, locks, preview, and unchanged anime regression tests.
- Modify `tests/test_daily18_logic.py`: retain booru/legal filter regression coverage; remove obsolete facts-source assertions only after replacements pass.

---

### Task 1: Pure RedGIFs policies and fail-closed candidate decisions

**Files:**
- Create: `bot/utils/daily18_redgifs.py`
- Create: `tests/test_daily18_redgifs.py`

**Interfaces:**
- Consumes: raw RedGIFs `dict[str, Any]`, a `RedgifsQueryRule`, a `RedgifsFeedPolicy`, and global `set[str]` seen keys.
- Produces: `REDGIFS_POLICIES`, `normalizuj_tag()`, `posud_kandidata()`, `serad_pravidla()`, `vyber_kandidata()`, `RedgifsMedia`, and `SelectionDiagnostics` for Tasks 2, 6, and 7.

- [ ] **Step 1: Write failing policy and normalization tests**

```python
# tests/test_daily18_redgifs.py
from random import Random

import pytest

from bot.utils.daily18_redgifs import (
    REDGIFS_POLICIES,
    normalizuj_tag,
    posud_kandidata,
    serad_pravidla,
)


def _gif(*tags: str, **overrides):
    value = {
        "id": "Abc123",
        "verified": True,
        "published": True,
        "userName": "verified_creator",
        "tags": list(tags),
        "duration": 12,
        "urls": {
            "hd": "https://media.redgifs.com/Abc123.mp4",
            "sd": "https://media.redgifs.com/Abc123-mobile.mp4",
            "poster": "https://media.redgifs.com/Abc123-poster.jpg",
        },
    }
    value.update(overrides)
    return value


def test_normalizace_zachova_viceslovny_tag():
    assert normalizuj_tag("  Natural_Tits  ") == "natural tits"
    assert normalizuj_tag("r/NSFWFunny") == "r/nsfwfunny"


@pytest.mark.parametrize(
    ("feed", "query", "tags"),
    [
        ("holka", "Solo Female", ("Solo", "Female")),
        ("holka", "Natural Tits", ("Natural Tits",)),
        ("holka", "MILF", ("MILF",)),
        ("holka", "Boobs", ("Boobs",)),
        ("kluk", "Solo Male", ("Solo", "Male Masturbation")),
        ("kluk", "Male Masturbation", ("Male Masturbation",)),
        ("kluk", "Twink", ("Twink",)),
        ("kluk", "Jerk Off", ("Jerk Off", "Cock")),
        ("sranda", "r/NSFWFunny", ("r/NSFWFunny",)),
        ("sranda", "Funny Porn", ("Funny Porn",)),
    ],
)
def test_schvalene_pravidlo_pusti_presnou_shodu(feed, query, tags):
    policy = REDGIFS_POLICIES[feed]
    rule = next(item for item in policy.rules if item.query == query)
    assert posud_kandidata(_gif(*tags), policy, rule, set()).reason is None


@pytest.mark.parametrize(
    "tags",
    [
        ("Teen", "Solo", "Female"),
        ("Barely Legal", "Natural Tits"),
        ("Schoolgirl", "Boobs"),
        ("Young Looking", "MILF"),
        ("Hidden Cam", "Solo", "Female"),
        ("Forced", "Twink"),
        ("Drugged", "Funny Porn"),
        ("Bestiality", "r/NSFWFunny"),
    ],
)
def test_rizikovy_tag_se_vzdy_odmitne(tags):
    policy = REDGIFS_POLICIES["holka"]
    rule = policy.rules[0]
    assert posud_kandidata(_gif(*tags), policy, rule, set()).reason.startswith("unsafe_")


def test_solo_female_vyzaduje_oba_tagy():
    policy = REDGIFS_POLICIES["holka"]
    rule = next(item for item in policy.rules if item.query == "Solo Female")
    assert posud_kandidata(_gif("Solo"), policy, rule, set()).reason == "rule_mismatch"


def test_muscular_girl_neprojde_do_kluka():
    policy = REDGIFS_POLICIES["kluk"]
    rule = next(item for item in policy.rules if item.query == "Solo Male")
    result = posud_kandidata(_gif("Solo", "Muscles", "Muscular Girl"), policy, rule, set())
    assert result.reason == "rule_mismatch"


def test_neovereny_a_videny_kandidat_neprojde():
    policy = REDGIFS_POLICIES["sranda"]
    rule = policy.rules[0]
    assert posud_kandidata(_gif("r/NSFWFunny", verified=False), policy, rule, set()).reason == "unverified"
    assert posud_kandidata(_gif("r/NSFWFunny"), policy, rule, {"redgifs:Abc123"}).reason == "already_seen"


def test_vazene_poradi_je_deterministicke_s_injektovanym_rng():
    first = [r.query for r in serad_pravidla(REDGIFS_POLICIES["holka"], Random(7))]
    second = [r.query for r in serad_pravidla(REDGIFS_POLICIES["holka"], Random(7))]
    assert first == second
    assert set(first) == {"Solo Female", "Natural Tits", "MILF", "Boobs"}
```

- [ ] **Step 2: Run the focused tests and confirm RED**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_redgifs.py -q
```

Expected: collection fails with `ModuleNotFoundError: bot.utils.daily18_redgifs`.

- [ ] **Step 3: Implement the immutable policy types and exact policy constants**

```python
# bot/utils/daily18_redgifs.py
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from random import Random
from typing import Any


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


REDGIFS_POLICIES = {
    "holka": RedgifsFeedPolicy(
        key="holka",
        rules=(
            RedgifsQueryRule("Solo Female", frozenset({"solo", "female"}), weight=4),
            RedgifsQueryRule("Natural Tits", frozenset({"natural tits"}), weight=3),
            RedgifsQueryRule("MILF", frozenset({"milf"}), weight=2),
            RedgifsQueryRule("Boobs", frozenset({"boobs"}), weight=1),
        ),
        focus_any=frozenset({"female", "natural tits", "milf", "boobs", "tits", "pussy"}),
    ),
    "kluk": RedgifsFeedPolicy(
        key="kluk",
        rules=(
            RedgifsQueryRule("Solo Male", frozenset({"solo", "male masturbation"}), weight=4),
            RedgifsQueryRule("Male Masturbation", frozenset({"male masturbation"}), weight=3),
            RedgifsQueryRule("Twink", frozenset({"twink"}), weight=2),
            RedgifsQueryRule(
                "Jerk Off",
                frozenset({"jerk off"}),
                frozenset({"male masturbation", "cock", "big dick", "daddy", "twink"}),
                1,
            ),
        ),
        focus_any=frozenset({"male masturbation", "twink", "jerk off", "cock", "big dick", "daddy"}),
    ),
    "sranda": RedgifsFeedPolicy(
        key="sranda",
        rules=(
            RedgifsQueryRule("r/NSFWFunny", frozenset({"r/nsfwfunny"}), weight=2),
            RedgifsQueryRule("Funny Porn", frozenset({"funny porn"}), weight=1),
        ),
        focus_any=frozenset({"r/nsfwfunny", "funny porn"}),
    ),
}


def normalizuj_tag(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().strip()
    return re.sub(r"[\s_-]+", " ", value)
```

- [ ] **Step 4: Implement fail-closed safety, scoring, and weighted ordering**

Implement exact-match sets for age and consent phrases plus token-root checks for the existing legal/extreme roots. `posud_kandidata()` must return one of the stable reasons used by diagnostics and tests:

```python
AGE_AMBIGUOUS = frozenset(
    {"teen", "teens", "teenager", "young", "young looking", "barely legal", "schoolgirl", "schoolboy"}
)
CONSENT_RISK = frozenset(
    {"rape", "forced", "non consent", "drugged", "sleeping", "hidden cam", "hidden camera", "unaware", "blackmail", "incest"}
)


def serad_pravidla(policy: RedgifsFeedPolicy, rng: Random) -> list[RedgifsQueryRule]:
    # Efraimidis–Spirakis weighted random permutation; no duplicated rules.
    return sorted(policy.rules, key=lambda r: -math.log(max(rng.random(), 1e-12)) / r.weight)


def posud_kandidata(
    raw: dict[str, Any],
    policy: RedgifsFeedPolicy,
    rule: RedgifsQueryRule,
    seen: set[str],
) -> CandidateDecision:
    ident = str(raw.get("id") or "").strip()
    author = str(raw.get("userName") or "").strip()
    if not ident or not author:
        return CandidateDecision(None, "missing_identity")
    if raw.get("verified") is not True:
        return CandidateDecision(None, "unverified")
    if raw.get("published") is not True:
        return CandidateDecision(None, "unpublished")

    raw_tags = raw.get("tags")
    if not isinstance(raw_tags, list):
        return CandidateDecision(None, "missing_tags")
    tags = frozenset(normalizuj_tag(str(tag)) for tag in raw_tags if str(tag).strip())
    if not tags:
        return CandidateDecision(None, "missing_tags")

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

    urls = raw.get("urls") if isinstance(raw.get("urls"), dict) else {}
    hd = str(urls.get("hd") or "")
    sd = str(urls.get("sd") or "")
    poster = str(urls.get("poster") or urls.get("thumbnail") or "")
    video = hd or sd
    if not video.startswith("https://") or not poster.startswith("https://"):
        return CandidateDecision(None, "missing_media")

    duration = raw.get("duration")
    quality = 2 if "solo" in tags else 0
    quality += 2 if hd.startswith("https://") else 0
    quality += 1  # HTTPS poster is mandatory above.
    if isinstance(duration, (int, float)) and 4 <= duration <= 45:
        quality += 1

    return CandidateDecision(
        RedgifsMedia(
            id=ident,
            video=video,
            video_sd=sd or None,
            poster=poster,
            author=author,
            page_url=f"https://www.redgifs.com/watch/{ident}",
            query=rule.query,
            tags=tuple(sorted(tags)),
            key=key,
            quality=quality,
        ),
        None,
    )


def vyber_kandidata(
    raw_items: list[dict[str, Any]],
    policy: RedgifsFeedPolicy,
    rule: RedgifsQueryRule,
    seen: set[str],
    rng: Random,
) -> tuple[RedgifsMedia | None, SelectionDiagnostics]:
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
    max_quality = max(media.quality for media in accepted.values())
    best = [media for media in accepted.values() if media.quality >= max_quality - 1]
    selected = rng.choice(best)
    diagnostics.selected_id = selected.id
    return selected, diagnostics
```

Add `_unsafe_reason(tags)` immediately above `posud_kandidata()`. It returns
`unsafe_age`, `unsafe_consent`, or `unsafe_extreme` using the exact sets above,
the existing legal/extreme roots (`loli`, `shota`, `toddler`, `underage`,
`preteen`, `aged down`, `bestial`, `zoophil`, `necrophil`, `guro`, `gore`,
`snuff`, `scat`, `coprophag`, `vomit`, `urination`, `watersports`), and an exact
numeric-age regex that rejects values below 18. Otherwise it returns `None`.

- [ ] **Step 5: Run tests, lint the new module, and commit**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_redgifs.py -q
.\.venv\Scripts\python.exe -m ruff check bot/utils/daily18_redgifs.py tests/test_daily18_redgifs.py
.\.venv\Scripts\python.exe -m black --check bot/utils/daily18_redgifs.py tests/test_daily18_redgifs.py
```

Expected: all commands exit `0`.

Commit:

```powershell
git add bot/utils/daily18_redgifs.py tests/test_daily18_redgifs.py
git commit -m "feat: pridej presna daily18 redgifs pravidla"
```

---

### Task 2: RedGIFs HTTP pagination, diagnostics, and typed outcome

**Files:**
- Modify: `bot/services/daily18_service.py:211-311`
- Modify: `tests/test_daily18_service.py`

**Interfaces:**
- Consumes: `RedgifsFeedPolicy`, `serad_pravidla()`, `posud_kandidata()`, `vyber_kandidata()` from Task 1.
- Produces: `async Daily18Service.redgifs_video(policy, global_seen, rng) -> tuple[RedgifsMedia | None, SelectionDiagnostics]` for Task 6.

- [ ] **Step 1: Add failing transport tests for exact query and safe fallback**

Add an aiohttp fake that records `params` and returns page-specific `gifs` arrays:

```python
@pytest.mark.asyncio
async def test_redgifs_zkusi_dalsi_pravidlo_ale_ne_trending(monkeypatch):
    service = Daily18Service()
    calls = []
    service._sess = _fake_redgifs_session(
        calls,
        {
            "Solo Female": [_gif("Teen", "Solo", "Female")],
            "Natural Tits": [_gif("Natural Tits", id="GoodOne")],
        },
    )
    media, diag = await service.redgifs_video(
        policy=REDGIFS_POLICIES["holka"], global_seen=set(), rng=Random(7)
    )
    assert media is not None and media.id == "GoodOne"
    assert {call["tags"] for call in calls} <= {
        "Solo Female", "Natural Tits", "MILF", "Boobs"
    }
    assert all(call["type"] == "g" for call in calls)
    assert diag.rejected["unsafe_age"] == 1


@pytest.mark.asyncio
async def test_redgifs_429_skonci_bez_nepresneho_fallbacku():
    service = _service_with_status(429)
    media, diag = await service.redgifs_video(
        policy=REDGIFS_POLICIES["sranda"], global_seen=set(), rng=Random(1)
    )
    assert media is None
    assert diag.rejected["http_429"] >= 1
```

- [ ] **Step 2: Run both new tests and confirm they fail on the old signature**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_service.py -k "redgifs_zkusi or redgifs_429" -q
```

Expected: FAIL because the current method accepts `tagy`/`uz_videne` and returns a raw dict.

- [ ] **Step 3: Replace the one-query implementation with policy pagination**

Use the existing temporary-token request. For each weighted rule, try pages 1–3 in RNG-shuffled order with exactly:

```python
params = {
    "type": "g",
    "order": "trending",
    "count": "80",
    "page": str(page),
    "tags": rule.query,
}
```

Feed every raw item through `posud_kandidata()`, increment the stable diagnostics reason, deduplicate raw IDs within the run, and return from the first rule/page that has a non-empty best quality band. Stop safely on token failure, timeout, invalid JSON, 401, 403, or 429; retry only the next configured query/page on empty or fully rejected HTTP 200 data.

- [ ] **Step 4: Run the full service and pure-policy tests**

Run:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_service.py tests/test_daily18_redgifs.py -q
```

Expected: PASS.

- [ ] **Step 5: Commit the typed RedGIFs service**

```powershell
git add bot/services/daily18_service.py tests/test_daily18_service.py
git commit -m "feat: filtruj redgifs vysledky podle feedu"
```

---

### Task 3: Pure Wikimedia fact parsing, filtering, attribution, and dedup key

**Files:**
- Create: `bot/utils/daily18_facts.py`
- Create: `tests/test_daily18_facts.py`

**Interfaces:**
- Consumes: Wikimedia `events` JSON, seen fact keys, and an injected `Random`.
- Produces: `DailyFact`, `vyber_wikimedia_fakt()`, and `formatuj_fakt()` for Tasks 4, 6, and 7.

- [ ] **Step 1: Write failing facts tests**

```python
# tests/test_daily18_facts.py
from random import Random

from bot.utils.daily18_facts import formatuj_fakt, vyber_wikimedia_fakt


def _event(text, title="Zatmění Slunce", url="https://cs.wikipedia.org/wiki/Zatmění_Slunce", year=1999):
    return {
        "year": year,
        "text": text,
        "pages": [{"title": title, "content_urls": {"desktop": {"page": url}}}],
    }


def test_cely_cesky_fakt_obsahuje_konkretni_zdroj():
    payload = {"events": [_event("Nastalo úplné zatmění Slunce pozorovatelné v Evropě.")]}
    fact = vyber_wikimedia_fakt(payload, set(), Random(1))
    assert fact is not None
    value = formatuj_fakt(fact)
    assert value.startswith("**1999:** Nastalo úplné zatmění Slunce")
    assert "[Ověřit na Wikipedii](https://cs.wikipedia.org/wiki/" in value
    assert "CC BY-SA" in value


def test_nesouvisejici_stranka_se_nepouzije_jako_overeni():
    payload = {"events": [_event("V Brně vystoupil Buffalo Bill.", title="Brno")]}
    assert vyber_wikimedia_fakt(payload, set(), Random(1)) is None


def test_pochmurny_nebo_prilis_dlouhy_fakt_se_neorezava():
    war = _event("Začala válka a při bombardování zemřely stovky lidí.", title="Válka")
    long = _event("Zatmění Slunce " + "bylo pozorováno " * 100, title="Zatmění Slunce")
    assert vyber_wikimedia_fakt({"events": [war, long]}, set(), Random(1)) is None


def test_videny_fakt_se_neopakuje():
    event = _event("Nastalo úplné zatmění Slunce.")
    first = vyber_wikimedia_fakt({"events": [event]}, set(), Random(1))
    assert first is not None
    assert vyber_wikimedia_fakt({"events": [event]}, {first.key}, Random(1)) is None
```

- [ ] **Step 2: Run the new file and confirm import failure**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_facts.py -q
```

Expected: `ModuleNotFoundError: bot.utils.daily18_facts`.

- [ ] **Step 3: Implement `DailyFact` and strict parser**

```python
# bot/utils/daily18_facts.py
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from random import Random
from typing import Any
from urllib.parse import urlparse

WIKIPEDIA_LICENSE_URL = "https://creativecommons.org/licenses/by-sa/4.0/"
MAX_FACT_FIELD = 1024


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
```

Implement `vyber_wikimedia_fakt()` with whitespace normalization, final punctuation, Czech/English dark-topic hard filters, HTTPS host/path validation, meaningful token overlap between event text and page title, global seen rejection, positive science/culture/technology scoring, and random selection from `max_score - 1`.

- [ ] **Step 4: Run fact tests and style checks**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_facts.py -q
.\.venv\Scripts\python.exe -m ruff check bot/utils/daily18_facts.py tests/test_daily18_facts.py
.\.venv\Scripts\python.exe -m black --check bot/utils/daily18_facts.py tests/test_daily18_facts.py
```

Expected: PASS and both style commands exit `0`.

- [ ] **Step 5: Commit the pure facts module**

```powershell
git add bot/utils/daily18_facts.py tests/test_daily18_facts.py
git commit -m "feat: pridej zdrojovane wikimedia zajimavosti"
```

---

### Task 4: Replace Useless Facts and AI translation with Wikimedia HTTP

**Files:**
- Modify: `bot/services/daily18_service.py:313-388`
- Modify: `tests/test_daily18_service.py:70-120`
- Modify: `tests/test_daily18_logic.py:207-295`

**Interfaces:**
- Consumes: `vyber_wikimedia_fakt(payload, seen, rng)` from Task 3.
- Produces: `async Daily18Service.fakt(uz_videne, rng) -> DailyFact | None` for Task 6.

- [ ] **Step 1: Replace obsolete translation tests with failing Wikimedia request tests**

```python
@pytest.mark.asyncio
async def test_fakt_pouzije_prazske_datum_a_vrati_typed_source(monkeypatch):
    service = Daily18Service()
    session = _FakeJsonSession(
        {"events": [_event("Nastalo úplné zatmění Slunce.", title="Zatmění Slunce")]}
    )
    service._sess = lambda: _async_value(session)
    fact = await service.fakt(set(), Random(1), today=date(2026, 8, 11))
    assert session.urls == ["https://cs.wikipedia.org/api/rest_v1/feed/onthisday/events/08/11"]
    assert fact is not None and fact.source_url.startswith("https://cs.wikipedia.org/wiki/")


@pytest.mark.asyncio
async def test_fakt_pri_vypadku_nema_uselessfacts_fallback():
    service = _service_with_fact_status(503)
    assert await service.fakt(set(), Random(1), today=date(2026, 8, 11)) is None
```

- [ ] **Step 2: Run focused tests and confirm old code fails**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_service.py -k "fakt_" -q
```

Expected: FAIL on the old signature/source.

- [ ] **Step 3: Implement the Wikimedia request**

The implementation must build the URL from `today` (default `datetime.now(ZoneInfo("Europe/Prague")).date()`), send a stable contact User-Agent, require HTTP 200/valid dict JSON, and delegate all content decisions to `vyber_wikimedia_fakt()`.

Delete:

- `FAKT_URL` pointing to Useless Facts;
- `_vypada_cesky()` and its tests;
- `get_ai_service()` use and translation prompt;
- every `[:400]` fact truncation path.

- [ ] **Step 4: Run all fact/service/legacy logic tests**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_facts.py tests/test_daily18_service.py tests/test_daily18_logic.py -q
```

Expected: PASS.

- [ ] **Step 5: Commit the source replacement**

```powershell
git add bot/services/daily18_service.py tests/test_daily18_service.py tests/test_daily18_logic.py
git commit -m "fix: nahraď useknute fakty wikimedia zdrojem"
```

---

### Task 5: Global dedup and one post-success DB transaction

**Files:**
- Modify: `bot/database/queries/daily18_queries.py:31-169`
- Create: `tests/test_daily18_queries.py`

**Interfaces:**
- Produces: `videne_globalne(pool, prefix) -> set[str]`, `nahled_poradi(pool, feed) -> int`, and `zapis_uspesny_post(pool, *, feed, den, automaticky, poradi, media_key, fact_key, message_id) -> bool` for Task 6.
- Replaces: cog use of `dalsi_poradi()`, `zapamatuj()`, and `zapis_odeslani()`; keep old helpers only until Task 6 migrates all callers.

- [ ] **Step 1: Write fake-pool tests for read-only order and transactional success**

```python
# tests/test_daily18_queries.py
from datetime import date

import pytest

from bot.database.queries.daily18_queries import Daily18Queries


@pytest.mark.asyncio
async def test_nahled_poradi_jen_cte_a_pricte_jedna():
    conn = FakeConn(fetchval_result=8)
    assert await Daily18Queries.nahled_poradi(FakePool(conn), "holka") == 9
    assert conn.execute_calls == []


@pytest.mark.asyncio
async def test_uspesny_post_zapise_stav_a_oba_dedup_klice_v_transakci():
    conn = FakeConn()
    ok = await Daily18Queries.zapis_uspesny_post(
        FakePool(conn),
        feed="holka",
        den=date(2026, 8, 11),
        automaticky=True,
        poradi=9,
        media_key="redgifs:Abc123",
        fact_key="wikimedia:deadbeef",
        message_id=1536747365422071849,
    )
    assert ok is True
    assert conn.transaction_entered == 1
    assert any("daily18_state" in sql for sql, _ in conn.execute_calls)
    assert ("holka", "redgifs:Abc123") in conn.seen_pairs
    assert ("__facts__", "wikimedia:deadbeef") in conn.seen_pairs


@pytest.mark.asyncio
async def test_rucni_post_neprepise_last_posted():
    conn = FakeConn()
    await Daily18Queries.zapis_uspesny_post(
        FakePool(conn),
        feed="kluk",
        den=date(2026, 8, 11),
        automaticky=False,
        poradi=4,
        media_key="redgifs:X",
        fact_key=None,
        message_id=123,
    )
    state_sql, state_args = conn.execute_calls[0]
    assert "CASE WHEN $3" in state_sql
    assert state_args[2] is False
```

- [ ] **Step 2: Run tests and confirm missing methods**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_queries.py -q
```

Expected: FAIL with missing attributes.

- [ ] **Step 3: Add the additive schema and methods**

`ensure_schema()` adds only:

```sql
ALTER TABLE daily18_state
ADD COLUMN IF NOT EXISTS last_message_id BIGINT;
```

`videne_globalne()` uses `SELECT klic FROM daily18_seen WHERE klic LIKE $1` with a caller-owned escaped prefix such as `redgifs:%`. `nahled_poradi()` returns `COALESCE(SELECT poradi, 0) + 1` without mutation.

`zapis_uspesny_post()` acquires one connection and one `conn.transaction()`, upserts `poradi`, conditionally updates `last_posted`, stores `last_message_id`, and inserts non-null media/fact keys with `ON CONFLICT DO NOTHING`. It returns `False` when `pool is None` and raises on a real DB exception so the cog can stop the feed and log the message ID.

Use this exact signature:

```python
@staticmethod
async def zapis_uspesny_post(
    pool: asyncpg.Pool | None,
    *,
    feed: str,
    den: date,
    automaticky: bool,
    poradi: int,
    media_key: str,
    fact_key: str | None,
    message_id: int,
) -> bool:
```

- [ ] **Step 4: Run query tests and the existing daily18 suite**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_queries.py tests/test_daily18_cog.py -q
```

Expected: new query tests PASS; any cog failures should be only old API callers intentionally handled in Task 6.

- [ ] **Step 5: Commit the additive persistence API**

```powershell
git add bot/database/queries/daily18_queries.py tests/test_daily18_queries.py
git commit -m "fix: zapisuj daily18 stav az po uspesnem postu"
```

---

### Task 6: Side-effect-free payload build, per-feed locks, and post-success commit

**Files:**
- Modify: `bot/cogs/daily18_cog.py:27-378`
- Modify: `tests/test_daily18_cog.py`

**Interfaces:**
- Consumes: typed RedGIFs outcome from Task 2, typed fact from Task 4, and DB methods from Task 5.
- Produces: one locked `posli()` lifecycle used by the scheduled loop, `post_now`, and Task 7 preview helpers.

- [ ] **Step 1: Add failing lifecycle tests**

```python
@pytest.mark.asyncio
async def test_send_failure_nezvysi_poradi_ani_neulozi_seen(monkeypatch):
    response = SimpleNamespace(status=500, reason="test failure")
    channel = _FakeKanal(
        nsfw=True,
        send_error=discord.HTTPException(response, "test failure"),
    )
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs)
    commit = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "zapis_uspesny_post", commit)
    result = await cog.posli(Krmivo("holka", KANAL, "redgifs", "Holka dne"))
    assert "odeslání selhalo" in result
    commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_uspesny_send_commitne_message_id_media_a_fakt(monkeypatch):
    channel = _FakeKanal(nsfw=True, message_id=777)
    cog = _cog(channel)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs_with_fact)
    commit = AsyncMock(return_value=True)
    monkeypatch.setattr(Daily18Queries, "zapis_uspesny_post", commit)
    assert await cog.posli(Krmivo("holka", KANAL, "redgifs", "Holka dne")) == "odesláno"
    assert commit.await_args.kwargs["message_id"] == 777
    assert commit.await_args.kwargs["media_key"] == "redgifs:Abc123"
    assert commit.await_args.kwargs["fact_key"].startswith("wikimedia:")


@pytest.mark.asyncio
async def test_dva_soubezne_posty_stejneho_feedu_serializuje_lock(monkeypatch):
    tracker = ConcurrencyTracker()
    cog = _cog(_FakeKanal(nsfw=True, tracker=tracker))
    await asyncio.gather(cog.posli(HOLKA), cog.posli(HOLKA))
    assert tracker.max_active == 1


@pytest.mark.asyncio
async def test_anime_stale_pouziva_puvodni_booru_cestu(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True))
    cog.service.anime_obrazek = AsyncMock(return_value=_anime_post())
    await cog._priprav(ANIME, set(), set())
    cog.service.anime_obrazek.assert_awaited_once()
    cog.service.redgifs_video.assert_not_called()
```

- [ ] **Step 2: Run lifecycle tests and confirm failures against side-effectful `_ozdob()`**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_cog.py -k "send_failure or uspesny_send or soubezne or anime_stale" -q
```

Expected: FAIL on current order/commit/signatures.

- [ ] **Step 3: Remove free-form tag env configuration and enforce policies**

Delete `_env_seznam`, `TAGY_HOLKA`, `TAGY_KLUK`, `TAGY_SRANDA`, `TAGY_PODLE_KRMIVA`, and the disableable `JEN_OVERENI`. RedGIFs feeds resolve only through `REDGIFS_POLICIES[krmivo.klic]`; anime does not import or call RedGIFs policy code.

- [ ] **Step 4: Make preparation and decoration side-effect free**

Introduce:

```python
@dataclass
class PreparedDailyPost:
    media_key: str
    fact: DailyFact | None
    diagnostics: SelectionDiagnostics | None
    anime: dict | None = None
    redgifs: RedgifsMedia | None = None


async def _priprav(
    self,
    krmivo: Krmivo,
    media_seen: set[str],
    fact_seen: set[str],
) -> PreparedDailyPost | None:
    if krmivo.druh == "anime":
        anime = await self.service.anime_obrazek(media_seen)
        if anime is None:
            return None
        fact = await self.service.fakt(fact_seen, self._rng)
        return PreparedDailyPost(
            media_key=str(anime["klic"]),
            fact=fact,
            diagnostics=None,
            anime=anime,
        )

    if krmivo.druh == "redgifs":
        policy = REDGIFS_POLICIES[krmivo.klic]
        media, diagnostics = await self.service.redgifs_video(
            policy=policy,
            global_seen=media_seen,
            rng=self._rng,
        )
        self._last_diagnostics[krmivo.klic] = diagnostics
        if media is None:
            return None
        fact = await self.service.fakt(fact_seen, self._rng)
        return PreparedDailyPost(
            media_key=media.key,
            fact=fact,
            diagnostics=diagnostics,
            redgifs=media,
        )

    raise ValueError(f"neznámý druh krmiva {krmivo.druh!r}")


async def _ozdob(
    self,
    prepared: PreparedDailyPost,
    krmivo: Krmivo,
    poradi: int,
) -> dict:
    cislo = f" #{poradi}" if poradi else ""

    if prepared.anime is not None:
        anime = prepared.anime
        embed = discord.Embed(title=f"{krmivo.nadpis}{cislo}", color=discord.Color.magenta())
        embed.set_image(url=str(anime["soubor"]))
        embed.add_field(
            name="Zdroj",
            value=f"[{anime['zdroj']} #{anime['id']}]({anime['odkaz']})",
        )
        if prepared.fact is not None:
            embed.add_field(
                name="💡 Věděli jste?",
                value=formatuj_fakt(prepared.fact),
                inline=False,
            )
        embed.set_footer(text="Automatický denní příspěvek • /daily18")
        return {"embed": embed}

    media = prepared.redgifs
    if media is None:
        raise ValueError("prepared post nemá anime ani RedGIFs médium")
    embed = discord.Embed(
        title=f"{krmivo.nadpis}{cislo}",
        url=media.page_url,
        color=discord.Color.dark_red(),
    )
    embed.add_field(name="Kategorie", value=media.query, inline=True)
    embed.add_field(
        name="Tvůrce",
        value=f"[{media.author}]({media.page_url}) ✅",
        inline=True,
    )
    if prepared.fact is not None:
        embed.add_field(
            name="💡 Věděli jste?",
            value=formatuj_fakt(prepared.fact),
            inline=False,
        )
    embed.set_footer(text="RedGifs • ověřený tvůrce • /daily18")

    payload: dict = {"embed": embed}
    mp4 = await self.service.stahni(media.video)
    gif = await self.service.video_na_gif(mp4) if mp4 else None
    if gif:
        filename = f"{krmivo.klic}.gif"
        embed.set_image(url=f"attachment://{filename}")
        payload["file"] = discord.File(io.BytesIO(gif), filename=filename)
    else:
        embed.set_image(url=media.poster)
        embed.description = f"▶️ **[Přehrát video]({media.page_url})**"
    return payload
```

Neither method may write DB state or call Discord. The code above keeps the
current GIF conversion/fallback behavior and makes the chosen media/fact explicit.

- [ ] **Step 5: Implement the locked `posli()` lifecycle**

Initialize `self._feed_locks = {key: asyncio.Lock() for key in ("holka", "kluk", "sranda", "anime")}`, `self._commit_blocked: set[str] = set()`, `self._last_diagnostics: dict[str, SelectionDiagnostics] = {}`, and `self._rng = Random()`.

Within the feed lock:

1. reject if DB pool is missing or feed is commit-blocked;
2. load global `redgifs:%` seen keys for RedGIFs, feed-local booru seen keys for anime, and `__facts__` seen keys;
3. prepare media and fact;
4. read next order;
5. build and send payload;
6. call `zapis_uspesny_post()` with returned Discord message ID;
7. on post-send DB exception add the feed to `_commit_blocked`, emit critical mod-log with message ID, and return a distinct failure string without attempting another send.

- [ ] **Step 6: Run cog, service, query, policy, and facts tests**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_cog.py tests/test_daily18_queries.py tests/test_daily18_service.py tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_logic.py -q
```

Expected: PASS.

- [ ] **Step 7: Commit the lifecycle migration**

```powershell
git add bot/cogs/daily18_cog.py tests/test_daily18_cog.py
git commit -m "fix: odesilej daily18 atomicky podle uspesne zpravy"
```

---

### Task 7: Safe admin preview, richer status, and useful diagnostics

**Files:**
- Modify: `bot/cogs/daily18_cog.py:351-460`
- Modify: `tests/test_daily18_cog.py`

**Interfaces:**
- Consumes: the same `_priprav()` and policy objects as real posting.
- Produces: `/daily18 preview`, policy-rich `/daily18 status`, and stable diagnostic summary strings.

- [ ] **Step 1: Write failing preview/status tests**

```python
@pytest.mark.asyncio
async def test_preview_mimo_cilovy_nsfw_kanal_nestahuje_obsah():
    cog = _cog(_FakeKanal(nsfw=True, channel_id=999))
    interaction = _FakeInteraction(channel_id=999)
    cog._priprav = AsyncMock()
    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))
    cog._priprav.assert_not_awaited()
    assert "cílovém 18+ kanálu" in interaction.last_ephemeral


@pytest.mark.asyncio
async def test_preview_nemeni_db_ani_poradi(monkeypatch):
    cog = _cog(_FakeKanal(nsfw=True, channel_id=HOLKA.kanal_id))
    interaction = _FakeInteraction(channel_id=HOLKA.kanal_id)
    monkeypatch.setattr(cog, "_priprav", _prepared_redgifs_with_fact)
    commit = AsyncMock()
    monkeypatch.setattr(Daily18Queries, "zapis_uspesny_post", commit)
    await cog.preview.callback(cog, interaction, app_commands.Choice(name="holka", value="holka"))
    commit.assert_not_awaited()
    assert interaction.last_embed.fields


def test_diagnostika_ukaze_konkretni_pocty():
    diag = SelectionDiagnostics()
    diag.reject("unsafe_age")
    diag.reject("unsafe_age")
    diag.reject("already_seen")
    assert format_diagnostics(diag) == "unsafe_age=2, already_seen=1"
```

- [ ] **Step 2: Run the three tests and confirm preview is missing**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_cog.py -k "preview or diagnostika" -q
```

Expected: FAIL because the command/helpers do not exist.

- [ ] **Step 3: Implement `/daily18 preview` with the same production selector**

Add the same four feed choices as `post_now`. Require both `interaction.channel_id == krmivo.kanal_id` and `TextChannel.is_nsfw()`. Build an ephemeral preview with title, selected query, normalized tags, creator/source link, complete fact/source, and diagnostic reject counts. Do not call `nahled_poradi()`, `channel.send()`, or any write method.

- [ ] **Step 4: Expand `/daily18 status` and scheduled failure logs**

For each RedGIFs feed render configured query names from `REDGIFS_POLICIES`, `Ověření tvůrce: povinné`, last-post state, pause state, and last in-memory diagnostics. When scheduled selection fails, send the aggregated reasons through `embed_logger` rather than only `zdroj nevrátil nic použitelného`.

- [ ] **Step 5: Run tests and commit admin UX**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_cog.py -q
git add bot/cogs/daily18_cog.py tests/test_daily18_cog.py
git commit -m "feat: pridej bezpecny daily18 preview a diagnostiku"
```

Expected: tests PASS and commit succeeds.

---

### Task 8: Full verification, stale-code scan, and code-quality gates

**Files:**
- Modify only files already changed if a formatter or verified test failure requires it.

**Interfaces:**
- Consumes: all earlier tasks.
- Produces: a locally verified commit series ready for CI and deployment.

- [ ] **Step 1: Scan for prohibited legacy behavior**

Run:

```powershell
rg -n "uselessfacts|djtech|_vypada_cesky|DAILY18_TAGS_|DAILY18_VERIFIED_ONLY|\[:400\]|Cute|Babe|Girlfriend|Muscle|\bMale\b|\bFunny\b|Silly" bot/cogs/daily18_cog.py bot/services/daily18_service.py bot/utils/daily18_*.py
```

Expected: no legacy source/config/truncation hits. Approved `Funny Porn`, `Solo Male`, `Male Masturbation`, comments explaining removed tags, and test fixtures are allowed only when the surrounding line proves the approved exact policy.

- [ ] **Step 2: Run the complete Daily18 test slice**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py -q
```

Expected: all PASS.

- [ ] **Step 3: Run the full unit suite**

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Expected: all non-integration tests PASS with no collection errors.

- [ ] **Step 4: Run formatting, import, lint, and type gates on changed files**

```powershell
.\.venv\Scripts\python.exe -m black --check bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py
.\.venv\Scripts\python.exe -m isort --check-only bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py
.\.venv\Scripts\python.exe -m ruff check bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py
.\.venv\Scripts\python.exe -m mypy bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py
```

Expected: every command exits `0`. If Black/isort report changes, run their non-check form only on the listed files, review the diff, then repeat all four checks.

- [ ] **Step 5: Review the final diff and create a verification commit only if needed**

```powershell
git diff --check
git status --short
git log --oneline -8
```

Expected: no unrelated changes and no whitespace errors. If formatting or test fixes produced a diff:

```powershell
git add bot tests
git commit -m "test: over daily18 content pipeline"
```

---

### Task 9: CI, controlled Contabo rollout, and live evidence

**Files:**
- Production read/backup target: `/opt/VSB_BOT/docker-compose.yml` on Contabo.
- Production DB tables: `daily18_state`, `daily18_seen` in the VŠB PostgreSQL database.
- No HomePL container may be restarted.

**Interfaces:**
- Consumes: pushed `main`, Docker image `kashek420/vsb_bot:PROD`, and the existing Contabo VŠB compose stack.
- Produces: exact image/digest, healthy authenticated bot, live policy probe, registered commands, and verified Discord Daily18 output.

- [ ] **Step 1: Push main and capture the commit SHA**

```powershell
$daily18Sha = git rev-parse HEAD
git push origin main
Write-Output $daily18Sha
```

Expected: push succeeds and `$daily18Sha` is the implementation head.

- [ ] **Step 2: Wait for every required GitHub workflow**

```powershell
gh run list --branch main --commit $daily18Sha --limit 20
```

Required successful workflows: `Pre-commit (policy & formatting)`, `Ruff Lint`, `Format Check (black + isort)`, `Mypy Type Check`, `Build & Push Docker Image`, `Tests (uv)`, and `Integration tests (Postgres)`. Do not deploy if any required run is queued, running, cancelled, or failed.

- [ ] **Step 3: Read and back up the exact production state before mutation**

From Windows, run read-only inspection first:

```powershell
ssh -p 2222 -i "$env:USERPROFILE\.ssh\id_ed25519" root@77.237.243.195 "docker inspect vsb_bot-bot-1 --format 'image={{.Config.Image}} id={{.Image}} started={{.State.StartedAt}} labels={{json .Config.Labels}}'; cd /opt/VSB_BOT && docker compose config --images"
```

Then create a timestamped root-only backup on Contabo containing the compose file and PostgreSQL dumps of only `daily18_state` and `daily18_seen`. Never print `.env` values.

- [ ] **Step 4: Restore the VŠB bot to the normal PROD image path if it is still migration-pinned**

If inspection still shows `kashek420/vsb_bot:homepl-20260808`, edit only `/opt/VSB_BOT/docker-compose.yml` so the bot service uses `kashek420/vsb_bot:PROD` and the existing Watchtower opt-in label. Preserve networks, mounts, environment, ports, and all other services. Render `docker compose config` and verify the diff before recreation.

If it already uses `:PROD`, do not rewrite the compose file.

- [ ] **Step 5: Pull and recreate only the VŠB bot service**

On Contabo:

```bash
cd /opt/VSB_BOT
docker compose pull bot
docker compose up -d --no-deps bot
```

Expected: `vsb_bot-bot-1` is recreated from `kashek420/vsb_bot:PROD`; no HomePL or unrelated Contabo container changes state.

- [ ] **Step 6: Verify exact image, schema convergence, login, and command registration**

On Contabo:

```bash
docker inspect vsb_bot-bot-1 --format 'image={{.Config.Image}} id={{.Image}} started={{.State.StartedAt}}'
docker logs vsb_bot-bot-1 --since 10m 2>&1 | tail -n 250
```

Required evidence:

- running config is `kashek420/vsb_bot:PROD` and local digest matches the freshly pulled DockerHub image;
- logs show database/schema startup without error, Discord login/ready, and command sync;
- no Daily18 traceback, Useless Facts call, AI translation call, or repeated HTTP 4xx/5xx;
- the other Contabo services remain healthy.

- [ ] **Step 7: Run a read-only live selector probe inside the deployed image**

Use `docker exec` with a short Python invocation that imports `REDGIFS_POLICIES` and `Daily18Service`, selects one candidate for each of `holka`, `kluk`, and `sranda` with empty preview-only seen sets, and retrieves one Wikimedia fact. Print only feed, selected query, RedGIFs ID, normalized tags, rejection counts, full fact text length, and source host; do not print media URLs or tokens.

Required evidence:

- all three feeds return only their approved query/tag combinations;
- no chosen candidate has age/consent/extreme tags;
- the fact is complete, Czech, under 1024 formatted characters, and points to `cs.wikipedia.org`;
- the probe performs no DB writes and sends no Discord message.

- [ ] **Step 8: Verify the Discord surface and one actual post**

Through Discord in the exact target NSFW channel, invoke `/daily18 preview` for all three RedGIFs feeds. Confirm the displayed query, normalized tags, source link, and fact link. Then invoke `/daily18 post_now` for one feed and query Discord API with the configured bot token from inside the container to verify:

- one new bot message only;
- expected feed title and next consecutive order;
- source creator/page link;
- complete `💡 Věděli jste?` field with a clickable Wikipedia link;
- no unapproved or blocked tags;
- DB `daily18_state` order/message ID and both media/fact seen keys match that Discord message.

- [ ] **Step 9: Observe one restart and close the rollback window**

Restart only `vsb_bot-bot-1`, verify it logs in once, does not duplicate today's automatic post, and `/daily18 status` retains order/last-post state. Keep the timestamped compose/table backup until the next scheduled Daily18 cycle succeeds; then report its path and retention choice to the user.

---

## Plan Self-Review Checklist

- Spec sections covered: exact RedGIFs rules (Tasks 1–2), Wikimedia facts (Tasks 3–4), global dedup/ordering (Task 5), locked send lifecycle (Task 6), diagnostics/preview (Task 7), verification (Task 8), CI/deployment/live proof (Task 9), unchanged Hentai regression (Task 6).
- No task changes anime/Hentai selection, schedule, GIF conversion, or channels.
- Types are consistent across tasks: `RedgifsMedia`, `SelectionDiagnostics`, `DailyFact`, `PreparedDailyPost`.
- Persistence is mutated only by `zapis_uspesny_post()` after `channel.send()` returns a message ID.
- Live network and Discord use occur only in Task 9, never in unit tests.
