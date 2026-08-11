# Daily18 Content Quality Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make Daily18 select only feed-matching safe media, attach complete sourced Czech facts, expose persistent community ratings, learn only inside bounded approved policies, and publish user submissions solely through a validated moderator queue.

**Architecture:** Keep RedGIFs, Wikimedia, rating math, and submission URL decisions in small pure modules. Keep remote HTTP in `Daily18Service`, additive PostgreSQL persistence in `Daily18Queries`, persistent components in a focused view module, and Discord orchestration in `Daily18Cog`; only the cog may combine those layers and publish a message.

**Tech Stack:** Python 3.11–3.12, discord.py 2.3, aiohttp 3.9, asyncpg 0.29, PostgreSQL, pytest 9, pytest-asyncio, Ruff, Black, isort, mypy.

## Global Constraints

- Do not change the automatic `anime`/Hentai media source, booru queries, booru filtering, or image rendering path. It receives rating UI and may accept moderator-approved submissions from the same existing booru hosts only.
- RedGIFs production queries are exactly: girl `Solo Female`, `Natural Tits`, `MILF`, `Boobs`; boy `Solo Male`, `Male Masturbation`, `Twink`, `Jerk Off`; fun `r/NSFWFunny`, `Funny Porn`.
- Every RedGIFs result must be `verified`, `published`, tagged, HTTPS-backed, feed-matching, globally unseen, and free of legal, age-ambiguous, consent-risk, and extreme tags.
- RedGIFs safety must reuse the complete existing legal/extreme blocklist plus the real-person additions; never replace it with a hand-copied subset.
- Never fall back to generic RedGIFs trending, `Cute`, `Babe`, `Girlfriend`, `Muscle`, `Male`, `Gay`, `Funny`, or `Silly`.
- Facts come only from Czech Wikimedia On This Day; no Useless Facts fallback, AI translation, or string slicing.
- A displayed fact must be complete, fit the Discord field limit, and include a concrete HTTPS `cs.wikipedia.org/wiki/` link plus visible Wikipedia attribution.
- A failed Discord send must not increment order or consume media/fact dedup keys.
- Selection through send/commit is serialized across all feeds and instances by process plus PostgreSQL advisory locks; dedup insert conflicts are errors, not ignored successes.
- Every new post has persistent `👍`/`👎` controls. One non-bot user has at most one vote per message; toggling the same vote removes it.
- Learning may only reweight approved RedGIFs rules and score versioned allowlisted tags on already-safe candidates. It may not add query/tag keys or modify any hard gate; unavailable learning data must fall back to exact base policy.
- Only eligible votes from guild members present for at least seven days influence learning; all valid human votes remain visible in the displayed rating.
- User submissions are canonical allowlisted URLs, validated on submit and publication, moderator-approved, duplicate-protected, rate-limited, and never auto-published directly from user input.
- Every queue/post/vote transition is scoped by both guild and the stored target channel where applicable. Explicit media stays inside the matching NSFW channel, with mentions/previews suppressed in moderation responses.
- Media downloads accept only validated official CDN hosts and bounded MIME/duration/byte sizes; redirects, ports, credentials and private targets fail closed.
- Individual vote identities expire after 90 days while anonymous totals remain; rejected/used submission identities and notes are anonymized on the documented retention schedule.
- Normal queue mixing alternates approved submissions with automatic content per feed, so submissions ordinarily remain at or below roughly 50 percent.
- Unit tests mock RedGIFs, Wikimedia, Discord, and PostgreSQL and never call live services. The dedicated PostgreSQL integration test uses only the configured disposable integration database and is mandatory in integration CI.
- Never print or commit tokens, `.env` values, explicit downloaded media, or private production configuration.
- Keep the 08:00 schedule, channel IDs, GIF conversion, NSFW channel gate, and unrelated bot behavior unchanged.

---

## File Structure

- Create `bot/utils/daily18_redgifs.py`: immutable policies, tag normalization, safety decisions, candidate scoring, weighted rule ordering, typed media/diagnostics.
- Create `bot/utils/daily18_facts.py`: Wikimedia payload parsing, relevance/safety scoring, dedup key, complete Discord field formatting.
- Create `bot/utils/daily18_rating.py`: pure vote summary, eligibility, bounded learning signal, query multiplier, and tag-affinity math.
- Create `bot/utils/daily18_submissions.py`: canonical RedGIFs/booru URL parsing, queue models, feed/source matching, and pure alternation decisions.
- Modify `bot/services/daily18_service.py`: RedGIFs pagination and Wikimedia HTTP only; remove Useless Facts/AI translation.
- Modify `bot/database/queries/daily18_queries.py`: global seen lookup, post/vote/submission ledgers, bounded learning aggregates, read-only next order, and one post-success transaction.
- Create `bot/utils/daily18_components.py`: restart-safe rating view and small component helpers with static custom IDs.
- Modify `bot/cogs/daily18_cog.py`: per-feed/message locks, side-effect-free payload building, post-success DB write, preview/status/algorithm UX, submit/review queue commands, and fair queue selection.
- Create `tests/test_daily18_redgifs.py`: exhaustive pure RedGIFs policy tests.
- Create `tests/test_daily18_facts.py`: exhaustive pure Wikimedia fact tests.
- Create `tests/test_daily18_queries.py`: fake-pool tests for SQL ordering/transaction semantics.
- Modify `tests/test_daily18_service.py`: mocked RedGIFs/Wikimedia transport tests.
- Modify `tests/test_daily18_cog.py`: send ordering, locks, preview, and unchanged anime regression tests.
- Create `tests/test_daily18_rating.py`: vote display, eligibility, clamp, neutral-prior, and tag-affinity tests.
- Create `tests/test_daily18_submissions.py`: strict URL parser, state model, dedup/fairness, and source/feed tests.
- Create `tests/test_daily18_components.py`: persistent custom IDs, vote dispatch, and embed-refresh tests.
- Create `tests/integration/test_daily18_queries.py`: real PostgreSQL race, advisory-lock, constraint, and transition tests; skipped locally only without the repository's integration DB URL and mandatory in integration CI.
- Modify `tests/test_daily18_logic.py`: retain booru/legal filter regression coverage; remove obsolete facts-source assertions only after replacements pass.

---

### Task 1: Pure RedGIFs policies and fail-closed candidate decisions

**Files:**
- Create: `bot/utils/daily18_redgifs.py`
- Create: `tests/test_daily18_redgifs.py`
- Modify: `bot/utils/daily18_logic.py`
- Modify: `tests/test_daily18_logic.py`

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

- [ ] **Step 4: Implement complete shared fail-closed safety, media-host checks, scoring, and weighted ordering**

Expose or move the complete existing legal/extreme tag collection from
`daily18_logic.py` so both booru and RedGIFs call one shared implementation;
never hand-copy a subset. Add exact-match age/consent sets and a safety tokenizer
that recognizes whitespace, `_`, `-`, `/`, and all bracket types without
destroying the exact `r/NSFWFunny` tag used for feed matching. Parameterize tests
over every current blocked value, including `child`, `infant`, `baby`,
`elementary_school`, `cannibalism`, `amputee`, and `emetophilia`, plus separator
fixtures. `posud_kandidata()` must return one of the stable reasons used by
diagnostics and tests:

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
    if not is_allowed_redgifs_media_url(video) or not is_allowed_redgifs_media_url(poster):
        return CandidateDecision(None, "missing_media")

    duration_raw = raw.get("duration")
    duration = float(duration_raw) if isinstance(duration_raw, (int, float)) else None
    if duration is not None and (duration <= 0 or duration > 120):
        return CandidateDecision(None, "invalid_duration")
    quality = 2 if "solo" in tags else 0
    quality += 2 if hd.startswith("https://") else 0
    quality += 1  # HTTPS poster is mandatory above.
    if duration is not None and 4 <= duration <= 45:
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
the complete shared existing legal/extreme predicate, and an exact numeric-age
regex that rejects values below 18. Otherwise it returns `None`.

`is_allowed_redgifs_media_url()` parses rather than prefix-checks: exact HTTPS,
no credentials or explicit port, hostname `redgifs.com` or a dot-delimited
subdomain ending `.redgifs.com`, and no IP literal. Lookalikes such as
`redgifs.com.evil.test` fail. Redirect validation and DNS/private-address checks
remain transport responsibilities in Tasks 2/6/9.

`duration` metadata, when present, is converted to `duration_seconds`; values
`<= 0` or `> 120` hard-reject with `invalid_duration` before any download. Tests
cover both bounds and propagation into `RedgifsMedia`.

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
git add bot/utils/daily18_redgifs.py bot/utils/daily18_logic.py tests/test_daily18_redgifs.py tests/test_daily18_logic.py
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

`videne_globalne()` uses `SELECT klic FROM daily18_seen WHERE klic LIKE $1` with a caller-owned escaped prefix such as `redgifs:%`. `nahled_poradi()` returns `COALESCE(SELECT poradi, 0) + 1` without mutation. Both accept the dedicated `asyncpg.Connection` held by the caller.

Add an async context manager `post_lock(pool)` that acquires one connection,
executes a fixed bigint `pg_advisory_lock`, yields that connection, and always
executes matching unlock before releasing it. A missing pool is an explicit
error for a real post. `zapis_uspesny_post()` opens one transaction on the
provided connection, upserts `poradi`, conditionally updates `last_posted`,
stores `last_message_id`, and inserts non-null media/fact keys with
`ON CONFLICT DO NOTHING RETURNING klic`. Each expected insert must return a row;
otherwise raise so the cog stops the feed and records the Discord message ID.

Use this exact signature:

```python
@staticmethod
async def zapis_uspesny_post(
    conn: asyncpg.Connection,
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

Fake-connection tests cover advisory acquire/release on success and exception,
transaction rollback, and dedup conflict raising rather than silently returning
success. Task 6 migrates all callers to hold the lock from selection through
send/commit.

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
    max_output_bytes: int,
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
    mp4 = await self.service.stahni_redgifs(media.video, max_bytes=64 * 1024 * 1024)
    gif = (
        await self.service.video_na_gif(mp4, max_output_bytes=max_output_bytes)
        if mp4
        else None
    )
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

`stahni_redgifs()` must stream rather than unbounded `read()`, require an
allowlisted RedGIFs CDN URL and expected video MIME, enforce connect/total
timeouts and 64 MiB input maximum, reject credentials/ports/IP literals, and
disable redirects or validate every redirect hop including resolved non-public
IP rejection. Candidate metadata duration over 120 seconds is already a hard
candidate rejection. `posli()` passes the live target guild's `filesize_limit`
explicitly into `_ozdob()` as `max_output_bytes`; `_ozdob()` has no hidden
`kanal` dependency. GIF conversion uses FFmpeg's bounded output (`-fs`) plus a
hard timeout/bounded stream or temp-file monitor, terminates the process when the
limit is reached, and returns no attachment when the result reaches/exceeds the
limit; then the existing safe poster /
canonical RedGIFs page fallback is used. Tests cover over-limit chunks, bad MIME,
redirect to private/lookalike host, timeout, and oversized output.

- [ ] **Step 5: Implement the locked `posli()` lifecycle**

Initialize `self._feed_locks = {key: asyncio.Lock() for key in ("holka", "kluk", "sranda", "anime")}`, one `self._global_post_lock = asyncio.Lock()`, `self._commit_blocked: set[str] = set()`, `self._last_diagnostics: dict[str, SelectionDiagnostics] = {}`, and `self._rng = Random()`.

Within the feed lock and then the global process lock, acquire one dedicated DB
connection plus a fixed PostgreSQL session advisory lock. Keep both through the
following lifecycle and pass that connection to all reads and the final write:

1. reject if DB pool is missing or feed is commit-blocked;
2. load global `redgifs:%` seen keys for RedGIFs, feed-local booru seen keys for anime, and `__facts__` seen keys;
3. prepare media and fact;
4. read next order;
5. build the payload with `max_output_bytes=channel.guild.filesize_limit`;
6. immediately re-check the exact target channel ID and current `is_nsfw()`;
   a test flips NSFW during preparation and proves `send()` is not called;
7. send the payload;
8. call `zapis_uspesny_post()` on the same connection with returned Discord
   message ID; each dedup `INSERT ... ON CONFLICT DO NOTHING RETURNING` must
   return one row, otherwise raise a critical inconsistency;
9. on post-send DB exception add the feed to `_commit_blocked`, emit critical
   mod-log with message ID, and return a distinct failure string without
   attempting another send;
10. always release the PostgreSQL advisory lock/connection and process locks.

The DB advisory lock serializes every Daily18 feed across bot instances. Unit
tests assert acquisition/release order and two cross-feed sends cannot overlap.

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

### Task 8: Persistent ratings, post ledger, and restart-safe Discord components

**Files:**
- Create: `bot/utils/daily18_rating.py`
- Create: `bot/utils/daily18_components.py`
- Modify: `bot/database/queries/daily18_queries.py`
- Modify: `bot/cogs/daily18_cog.py`
- Create: `tests/test_daily18_rating.py`
- Create: `tests/test_daily18_components.py`
- Modify: `tests/test_daily18_queries.py`
- Modify: `tests/test_daily18_cog.py`
- Create: `tests/integration/test_daily18_queries.py`

**Interfaces:**
- Consumes: the post-success lifecycle from Task 6 and Discord message ID returned by `channel.send()`.
- Produces: authoritative post/vote rows, a `VoteSummary`, persistent `Daily18RatingView`, one-vote toggle semantics, and a rating field refreshed in place.

- [ ] **Step 1: Write failing pure rating tests**

Cover at minimum:

```python
def test_summary_without_votes_is_human_readable():
    assert format_vote_summary(VoteSummary(0, 0)) == "Zatím bez hlasů"


def test_summary_shows_counts_and_positive_percentage():
    assert format_vote_summary(VoteSummary(12, 2)) == "👍 12 · 👎 2 · 86 %"


def test_member_must_be_present_seven_full_days_for_learning(): ...


@pytest.mark.parametrize(
    ("likes", "dislikes", "expected"),
    [(1000, 0, 1.30), (0, 1000, 0.70), (0, 0, 1.0)],
)
def test_query_multiplier_is_neutral_prior_and_clamped(...): ...


def test_tag_affinity_requires_five_eligible_votes_and_is_clamped(): ...
```

The pure module owns constants `LEARNING_WINDOW_DAYS = 90`,
`MIN_TAG_DISTINCT_VOTERS = 5`, `QUERY_MULTIPLIER_MIN = 0.70`,
`QUERY_MULTIPLIER_MAX = 1.30`, `TAG_AFFINITY_SCALE = 0.75`, and candidate tag
bonus bounds `-2.0..2.0`.

- [ ] **Step 2: Run the pure tests and confirm the module is missing**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_rating.py -q
```

Expected: FAIL on import before implementation.

- [ ] **Step 3: Implement the pure model and formatting**

Create immutable `VoteSummary(likes: int, dislikes: int)`, validated vote values,
`je_hlas_zpusobily(joined_at, now)`, `learning_signal()`,
`query_multiplier()`, `tag_affinity()` and `format_vote_summary()`.
Percent is `round(100 * likes / (likes + dislikes))`; no votes uses the exact
empty text above. Pure helpers must tolerate no statistics and return neutral
values without importing Discord or asyncpg.

- [ ] **Step 4: Add failing post-ledger and vote transaction tests**

Extend fake-pool coverage to require:

- additive `daily18_posts` and `daily18_votes` schema with checks and FK;
- `zapis_uspesny_post()` writes the post ledger in its existing transaction;
- the post row stores guild, channel, feed, source kind, media key, optional
  query, normalized JSON tag list, submitter, optional submission ID, immutable
  `posted_at`, and anonymous rating totals initialized to zero;
- `prepni_hlas(message_id, user_id, vote, eligible)` inserts the first vote,
  removes an identical vote, changes an opposite vote, and returns aggregate
  likes/dislikes;
- an unknown message ID returns `None` and does not create an orphan vote;
- `prepni_hlas()` first locks the parent `daily18_posts` row, verifies the
  supplied guild/channel and 90-day voting window, then transitions the vote and
  atomically updates anonymous totals;
- a concurrent pair is serialized by the database and never produces two rows
  for one `(message_id, user_id)` even when no vote row existed initially;
- a real PostgreSQL integration test (not fake-pool only) races two identical
  first-click requests from the same user; serialization must produce the
  defined `insert → toggle-delete` result: no vote row and zero totals. A second
  case races two different users and expects two rows plus matching totals;
- `uklid_retenci(now)` deletes individual votes for posts older than 90 days
  while preserving post totals.

Extend `zapis_uspesny_post()` keyword arguments with:

```python
guild_id: int
channel_id: int
source_kind: str
query: str | None
tags: Sequence[str]
submitter_id: int | None = None
submission_id: int | None = None
```

All existing Task 5 fields stay mandatory. Serialize tags with the database's
normal JSON codec or an explicit JSON string accepted by asyncpg; never build
SQL from tags.

- [ ] **Step 5: Implement and test the restart-safe view**

`Daily18RatingView(timeout=None)` contains exactly two buttons with stable IDs
`daily18:vote:up` and `daily18:vote:down`. It receives an async vote callback
instead of owning the database. Register one instance with `bot.add_view()`
during cog startup, and pass a view on every real Daily18 `channel.send()`.

Tests must prove:

- static IDs and `timeout=None` survive constructing a fresh cog/view;
- every valid interaction immediately calls `defer(ephemeral=True)` before
  waiting for a lock or DB; bot users and DMs are rejected without a DB call;
- the stored post guild/channel must match the interaction guild/channel;
- eligibility is captured from `discord.Member.joined_at` at interaction time;
- a two-second per-user/message cooldown limits repeated writes while retaining
  the defined toggle semantics after the cooldown;
- per-message locks prevent lost embed updates during simultaneous votes;
- after the transaction the handler re-reads the authoritative aggregate under
  the message lock and coalesces a rapid dirty batch into at most one pending
  edit; it edits only the named `Hodnocení` field while retaining media, facts,
  footer and attachments;
- posts older than 90 days reject voting as closed and never recreate identity
  rows after retention cleanup;
- a DB error or unknown post yields a safe ephemeral message and no fake count.

Do not put a message ID into the custom ID. Infer it from
`interaction.message.id`, validate that it belongs to `daily18_posts`, then use
the authoritative aggregate returned by the transaction.

- [ ] **Step 6: Run the focused slice and commit**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_rating.py tests/test_daily18_components.py tests/test_daily18_queries.py tests/test_daily18_cog.py -q
.\.venv\Scripts\python.exe -m pytest -m integration tests/integration/test_daily18_queries.py -q -rs
git add bot/utils/daily18_rating.py bot/utils/daily18_components.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py tests/test_daily18_rating.py tests/test_daily18_components.py tests/test_daily18_queries.py tests/integration/test_daily18_queries.py tests/test_daily18_cog.py
git commit -m "feat: pridej hodnoceni daily18 prispevku"
```

Expected: tests PASS and one focused commit.
The integration command may explicitly skip only when local
`TEST_DATABASE_URL` is absent; it must pass in integration CI.

---

### Task 9: Validated user submissions, moderator queue, and fair publication

**Files:**
- Create: `bot/utils/daily18_submissions.py`
- Modify: `bot/services/daily18_service.py`
- Modify: `bot/database/queries/daily18_queries.py`
- Modify: `bot/cogs/daily18_cog.py`
- Create: `tests/test_daily18_submissions.py`
- Modify: `tests/test_daily18_service.py`
- Modify: `tests/test_daily18_queries.py`
- Modify: `tests/integration/test_daily18_queries.py`
- Modify: `tests/test_daily18_cog.py`

**Interfaces:**
- Consumes: exact RedGIFs/booru validators, feed locks, post-success transaction, and current channel/admin checks.
- Produces: `/daily18 submit`, `/daily18 queue`, `/daily18 review`, optional queue source for `post_now`, and scheduled auto/queue alternation.

- [ ] **Step 1: Write failing strict URL and queue-decision tests**

Accepted URL shapes are only HTTPS post URLs:

```text
https://www.redgifs.com/watch/<alphanumeric-id>
https://redgifs.com/watch/<alphanumeric-id>
https://danbooru.donmai.us/posts/<numeric-id>
https://konachan.com/post/show/<numeric-id>
https://yande.re/post/show/<numeric-id>
```

Normalize the host to lower case, remove a permitted `www.` only for RedGIFs,
drop query/fragment, validate exact path segments, and emit a canonical URL plus
`source_kind` and `source_id`. Reject HTTP, credentials, ports, redirects as
identity, subdomain/lookalike hosts, encoded separators, extra path segments,
unknown sources, and RedGIFs URLs for `anime` or booru URLs for non-anime feeds.

Pure tests also cover `QueueSource.AUTO`/`QUEUE`, alternating from the latest
successful post source, automatic selection when no approved item exists, and
the rule that normal queue use never follows another queue post.

- [ ] **Step 2: Implement pure URL parsing and data types**

Create immutable `SubmissionSource`, `SubmissionRecord`, status/source enums,
`parse_submission_url(feed, url)`, `validate_note()` and
`choose_scheduled_source(last_source, has_approved)`. Keep raw user URLs out of
embeds after canonicalization. Limit note to 300 Unicode characters after trim.

- [ ] **Step 3: Add mocked exact-item service validation**

For RedGIFs, fetch the exact ID through the API, rebuild the normal raw candidate
shape, and run `posud_kandidata()` against every approved rule for the requested
feed. Accept only when at least one rule and all global gates pass. Do not trust
tags embedded in the submitted URL or cached DB row. Load the guild's global
`redgifs:%` history at submit time and reject an already-published media key.

For anime, map each allowlisted host to the already-existing provider fetch for
that exact numeric post ID and run the current `je_zakazany` plus existing file,
rating and HTTPS checks. This explicit submission path may reuse/refactor the
current helpers, but the automatic anime query/provider order and rendered media
must remain behaviorally identical. Service tests mock all HTTP and prove a
removed/unpublished/unsafe/already-seen item fails closed.

Exact-item media fetch/download uses the same transport guard as Task 6:
source-specific official CDN hostname allowlist, no credentials/ports/IP
literals, every redirect revalidated against public DNS results, expected MIME,
120-second metadata duration limit, 64 MiB streamed input cap, conversion
timeout, and output bounded by `guild.filesize_limit`. Tests include a valid API
item whose media URL redirects to loopback and one whose body exceeds the cap.

- [ ] **Step 4: Add the additive queue schema and atomic query methods**

Create `daily18_submissions` exactly as the design specifies, including status
check, timestamps, nullable identity/note fields for retention, reviewer/use
fields, and a permanent unique index on `(guild_id, source_kind, source_id)` for
all statuses. A rejected or used source cannot be resubmitted.

Implement typed methods for:

- `vytvor_navrh(...)`: inside a transaction acquire deterministic user-scoped
  and source-scoped PostgreSQL advisory transaction locks, count pending rows,
  enforce maximum three plus maximum five creations in a rolling 24 hours, and
  map the permanent unique violation to a stable duplicate result;
- `cekajici_navrhy(guild_id, feed, limit, offset)` with bounded page size;
- `rozhodni_navrh(guild_id, id, reviewer_id, approve, reason)` using one
  conditional update from `pending` only;
- `dalsi_schvaleny(guild_id, feed)` without changing state;
- `systemove_odmitni(guild_id, id, reason)` only from `approved`;
- `posledni_source(guild_id, feed)` from the post ledger;
- `anonymizuj_navrhy(now)` nulls identity/free-text fields for rejected rows
  older than 30 days and used rows older than 180 days, also nulling the linked
  `daily18_posts.submitter_id` after 180 days while retaining source dedup; in
  the same cleanup transaction, pending older than 30 days and approved older
  than 90 days first become `rejected` with fixed reason `expired`.

The existing `zapis_uspesny_post()` must, when `submission_id` is not null,
atomically update exactly one `approved` row to `used` with the same message ID.
If that conditional update does not affect one row, raise and let the existing
post-send commit protection stop the feed.

- [ ] **Step 5: Implement `/daily18 submit`, queue, and review commands**

`submit` is open to human guild members only and must verify both exact target
channel ID and `TextChannel.is_nsfw()` before any fetch. Defer ephemerally before
network I/O, parse and validate the URL, fetch exact live metadata, then enqueue
the canonical source. Return the queue ID, normalized feed, and moderation state
without embedding explicit media. Enforce the pending limit and duplicates from
DB results, not local prechecks.

`queue` and `review` use the project's existing administrator authorization
pattern and scope every lookup/update by `interaction.guild_id`. After loading
the record, require the exact matching feed target channel and current NSFW flag.
For `queue`, derive the feed from the verified current target channel before the
DB query and pass it to `cekajici_navrhy`; never load mixed-feed rows first.
Queue is ephemeral and paginated/bounded; canonical links use `<url>` plus
suppress-embeds, notes are escaped, and responses set `AllowedMentions.none()`.
Review reason is trimmed to 300 characters. Approve/reject is one-time and logs
reviewer, decision and ID.
Attempt a concise submitter DM after review; catch forbidden/not-found/network
errors without rolling back the decision.

- [ ] **Step 6: Integrate revalidation and fair source selection**

Scheduled `posli()` checks the last successful post source per guild/feed. When queue
is due, load but do not consume the oldest approved item, refetch it, and rerun
all hard gates under the global process/PostgreSQL post lock, including a fresh
global seen lookup. System-reject stale/unsafe/already-seen items and continue through a bounded
number of queue candidates. If the queue path yields nothing, use automatic
selection. If automatic selection yields nothing, a valid approved item may fill
the slot even when auto was due.

Add an optional `source` choice to admin `post_now`, default `auto`; only explicit
`queue` may consume an approved item. Preview remains read-only and does not
reserve/consume queue entries. On successful use, best-effort DM the submitter.
Store `source_kind="submission"`, submitter and submission ID in the post row;
normal automatic rows use `source_kind="automatic"`.

Add one idempotent `tasks.loop(hours=24)` cleanup owned by `Daily18Cog`. It waits
for bot readiness, acquires a dedicated cleanup PostgreSQL advisory lock (a key
different from the post lock), calls `uklid_retenci(now)` and
`anonymizuj_navrhy(now)`, and logs only aggregate expired/anonymized/deleted
counts. Start it once with the cog and cancel it on unload. A second bot instance
that cannot obtain `pg_try_advisory_lock` skips the cycle. Tests verify lifecycle,
single-run locking, expiry cutoffs and one aggregated error log without stopping
posting.

- [ ] **Step 7: Run focused tests and commit**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_submissions.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py -q
.\.venv\Scripts\python.exe -m pytest -m integration tests/integration/test_daily18_queries.py -q -rs
git add bot/utils/daily18_submissions.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py tests/test_daily18_submissions.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/integration/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py
git commit -m "feat: pridej moderovanou daily18 frontu"
```

Expected: strict parser, atomic queue, revalidation, unchanged automatic anime
regression, and fair scheduling tests all PASS.
The integration command may explicitly skip only without a local test DB and is
mandatory in CI.

---

### Task 10: Bounded learning from eligible ratings and admin transparency

**Files:**
- Modify: `bot/utils/daily18_rating.py`
- Modify: `bot/utils/daily18_redgifs.py`
- Modify: `bot/database/queries/daily18_queries.py`
- Modify: `bot/services/daily18_service.py`
- Modify: `bot/cogs/daily18_cog.py`
- Modify: `tests/test_daily18_rating.py`
- Modify: `tests/test_daily18_redgifs.py`
- Modify: `tests/test_daily18_queries.py`
- Modify: `tests/test_daily18_service.py`
- Modify: `tests/test_daily18_cog.py`

**Interfaces:**
- Consumes: eligible vote rows, post query/tags, immutable base policies, and safe candidates from Tasks 1 and 8.
- Produces: `LearningProfile`, bounded effective rule weights/tag bonuses, base-policy fallback, `/daily18 algorithm`, and an admin freeze switch.

- [ ] **Step 1: Write failing pure adaptation tests**

Tests must prove:

- only configured query names and the versioned per-feed `LEARNABLE_TAGS`
  allowlist are considered; unknown DB tag/query keys are ignored;
- multiplier uses `(likes-dislikes)/(likes+dislikes+8)` and clamps to
  `0.70..1.30` even for extreme counts;
- tags with fewer than five distinct eligible voters have zero affinity;
- one user voting on many posts with the same query/tag contributes only their
  newest vote once to that query/tag aggregate;
- `tag_affinity = 0.75 * signal` after the distinct-voter threshold;
- candidate tag bonuses sum then clamp to `-2.0..2.0`;
- learned values only affect weighted rule ordering/quality score after all
  `posud_kandidata()` hard gates pass;
- an unsafe or mismatched candidate cannot be rescued by any positive score;
- a missing, frozen, anime, or invalid profile produces byte-equivalent base
  ordering inputs and zero affinity.

Use deterministic injected RNG rather than probabilistic assertions.

The source-code allowlist is exact:

```python
LEARNABLE_TAGS = {
    "holka": frozenset({"solo", "female", "natural tits", "milf", "boobs", "tits", "pussy"}),
    "kluk": frozenset({"solo", "male masturbation", "twink", "jerk off", "cock", "big dick", "daddy"}),
    "sranda": frozenset({"r/nsfwfunny", "funny porn"}),
}
```

- [ ] **Step 2: Add learning-state schema and 90-day aggregate query tests**

Add:

```sql
CREATE TABLE IF NOT EXISTS daily18_learning_state (
  guild_id BIGINT NOT NULL,
  feed TEXT NOT NULL,
  frozen BOOLEAN NOT NULL DEFAULT FALSE,
  updated_by BIGINT,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (guild_id, feed)
)
```

`nacti_learning_profile(guild_id, feed, now)` aggregates only
`eligible_for_learning = TRUE`, posts for the same guild/feed with
`posts.posted_at >= now - interval '90 days'`, and tags present in the exact
source-code `LEARNABLE_TAGS[feed]`. The time window never depends on mutable
`votes.updated_at`. Before counts, SQL/Python keeps only the newest row per
`(user_id, guild_id, feed, query)` and separately per
`(user_id, guild_id, feed, learnable_tag)`. Query aggregates use only non-null
post `query`; tag aggregates expand the stored JSON tag array and return likes,
dislikes and `COUNT(DISTINCT user_id)`. Use bound parameters for guild/feed/time.

`nastav_learning_frozen(...)` is an administrator-only caller concern but an
atomic upsert in the query layer. Database errors propagate to the cog, which
must log once and construct a frozen-neutral profile rather than failing media
selection.

- [ ] **Step 3: Integrate profiles without weakening policies**

Create immutable `LearningProfile` containing only effective multipliers and
tag affinities after pure validation/clamping and allowlist intersection. Change RedGIFs rule ordering to
multiply each immutable base `weight` by a profile value looked up by the exact
configured query. Change candidate ranking to add the clipped affinity for its
already-normalized, allowlisted real tags. Define
`effective_score: float = float(base_quality) + clip(sum(tag_affinities), -2.0, 2.0)`
and keep the best band at `max_effective_score - 1.0`. Keep base constants
untouched and do not mutate policy objects.

The cog loads a profile for `holka`, `kluk`, or `sranda` immediately before a
real or preview automatic selection. An exception, frozen profile, or no votes
uses neutral values. Do not load/apply a profile for `anime` or for validating a
submission's hard gates. Submission posts may later contribute tag votes but
have no query statistic.

- [ ] **Step 4: Add `/daily18 algorithm` transparency and freeze control**

The existing admin command group gets an ephemeral command with feed and an
optional `frozen: bool` argument. Without the argument it shows learning status,
90-day eligible vote count, each base/effective query weight, and bounded top
positive/negative tag affinities. With the argument, require the existing admin
authorization, persist the switch, log actor/feed/state, and then show the new
effective profile. Never expose voter identities.

Status output must clearly say when the selector is in neutral fallback due to
DB failure. Limit embed fields and tag rows so all Discord limits are respected.

- [ ] **Step 5: Run focused tests and commit**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_rating.py tests/test_daily18_redgifs.py tests/test_daily18_queries.py tests/test_daily18_service.py tests/test_daily18_cog.py -q
git add bot/utils/daily18_rating.py bot/utils/daily18_redgifs.py bot/database/queries/daily18_queries.py bot/services/daily18_service.py bot/cogs/daily18_cog.py tests/test_daily18_rating.py tests/test_daily18_redgifs.py tests/test_daily18_queries.py tests/test_daily18_service.py tests/test_daily18_cog.py
git commit -m "feat: uc daily18 z hodnoceni v bezpecnych mezich"
```

Expected: all focused tests PASS; source constants contain no learned query or
mutable safety configuration.

---

### Task 11: Full verification, stale-code scan, and code-quality gates

**Files:**
- Modify only files already changed if a formatter or verified test failure requires it.

**Interfaces:**
- Consumes: all earlier tasks.
- Produces: a locally verified commit series ready for CI and deployment.

- [ ] **Step 1: Scan for prohibited legacy behavior**

Run:

```powershell
rg -n "uselessfacts|djtech|_vypada_cesky|DAILY18_TAGS_|DAILY18_VERIFIED_ONLY|\[:400\]|Cute|Babe|Girlfriend|Muscle|\bMale\b|\bFunny\b|Silly" bot/cogs/daily18_cog.py bot/services/daily18_service.py bot/utils/daily18_*.py
rg -n "http://|INSERT.*query|UPDATE.*required_|UPDATE.*focus_|custom_id=.*message" bot/utils/daily18_*.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py
```

Expected: no legacy source/config/truncation hits and no learned/dynamic mutation of hard policies. Approved `Funny Porn`, `Solo Male`, `Male Masturbation`, canonical URL constants, comments explaining removed tags, and test fixtures are allowed only when the surrounding line proves the approved exact policy.

- [ ] **Step 2: Run the complete Daily18 test slice**

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_rating.py tests/test_daily18_submissions.py tests/test_daily18_components.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py -q
.\.venv\Scripts\python.exe -m pytest -m integration tests/integration/test_daily18_queries.py -q -rs
```

Expected: all PASS.

When the repository integration DB URL is configured, the integration file must
run rather than skip and prove the first-vote race, cross-connection advisory
post lock, queue rate/dedup constraints, and conditional `approved → used`
transition against real PostgreSQL. CI's integration job is a required gate.

- [ ] **Step 3: Run the full unit suite**

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Expected: all non-integration tests PASS with no collection errors.

- [ ] **Step 4: Run formatting, import, lint, and type gates on changed files**

```powershell
.\.venv\Scripts\python.exe -m black --check bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/utils/daily18_rating.py bot/utils/daily18_submissions.py bot/utils/daily18_components.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_rating.py tests/test_daily18_submissions.py tests/test_daily18_components.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/integration/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py
.\.venv\Scripts\python.exe -m isort --check-only bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/utils/daily18_rating.py bot/utils/daily18_submissions.py bot/utils/daily18_components.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_rating.py tests/test_daily18_submissions.py tests/test_daily18_components.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/integration/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py
.\.venv\Scripts\python.exe -m ruff check bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/utils/daily18_rating.py bot/utils/daily18_submissions.py bot/utils/daily18_components.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_rating.py tests/test_daily18_submissions.py tests/test_daily18_components.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/integration/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py
.\.venv\Scripts\python.exe -m mypy bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/utils/daily18_rating.py bot/utils/daily18_submissions.py bot/utils/daily18_components.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/cogs/daily18_cog.py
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

### Task 12: CI, controlled Contabo rollout, and live evidence

**Files:**
- Production read/backup target: `/opt/VSB_BOT/docker-compose.yml` on Contabo.
- Production DB tables: `daily18_state`, `daily18_seen`, `daily18_posts`, `daily18_votes`, `daily18_submissions`, and `daily18_learning_state` in the VŠB PostgreSQL database.
- No HomePL container may be restarted.

**Interfaces:**
- Consumes: pushed `main`, Docker image `kashek420/vsb_bot:PROD`, and the existing Contabo VŠB compose stack.
- Produces: exact image/digest, healthy authenticated bot, converged additive schema, live policy/learning probes, registered commands, persistent rating controls, a real moderated queue round-trip, and verified Discord Daily18 output.

- [ ] **Step 0: Quiesce production and capture rollback before publishing a new image**

Before the Git push that can publish a mutable `PROD` tag, read the exact running
container image/config, compose rendering, Watchtower label and Daily18 state.
Create the timestamped root-only compose/schema/data backup, immutable local
rollback image tag and rollback override described below. Record every feed's
pause state and pause all four feeds in PostgreSQL.

Create a timestamped rollout compose override that changes only the bot's
Watchtower opt-in label to false. Recreate only the bot with the current local
image plus this override, without pulling, and assert its image ID did not
change. If Watchtower was already disabled/pinned, still render and verify the
override. Keep using this override for every rollout recreate until all live
checks pass. This removes the race where Watchtower deploys the new `PROD` tag
between CI publication and backup/verification. No HomePL or unrelated Contabo
service may change state.

- [ ] **Step 1: Integrate the reviewed worktree branch into current main and push the exact SHA**

```powershell
# Run from the primary repository checkout, not from the feature worktree.
git fetch origin
$daily18Sha = git -C .worktrees/daily18-content-quality rev-parse HEAD
# If origin/main advanced since the worktree base, integrate it in the feature
# worktree and repeat Task 11 before continuing.
git merge --ff-only feat/daily18-content-quality
if ((git rev-parse HEAD) -ne $daily18Sha) { throw "main is not implementation HEAD" }
git push origin main
$remoteMain = (git ls-remote origin refs/heads/main).Split("`t")[0]
if ($remoteMain -ne $daily18Sha) { throw "origin/main mismatch" }
```

Expected: primary checkout `main`, feature HEAD and `origin/main` are exactly the
same reviewed implementation SHA. Never push stale local main from inside the
feature worktree.

- [ ] **Step 2: Wait for every required GitHub workflow**

```powershell
gh run list --branch main --commit $daily18Sha --limit 20
```

Required successful workflows: `Pre-commit (policy & formatting)`, `Ruff Lint`, `Format Check (black + isort)`, `Mypy Type Check`, `Build & Push Docker Image`, `Tests (uv)`, and `Integration tests (Postgres)`. Do not deploy if any required run is queued, running, cancelled, or failed.

- [ ] **Step 3: Re-check the quiesced production state before pulling**

From Windows, repeat read-only inspection:

```powershell
ssh -p 2222 -i "$env:USERPROFILE\.ssh\id_ed25519" root@77.237.243.195 "docker inspect vsb_bot-bot-1 --format 'image={{.Config.Image}} id={{.Image}} started={{.State.StartedAt}} labels={{json .Config.Labels}}'; cd /opt/VSB_BOT && docker compose config --images"
```

Verify the Step 0 backup exists and is root-only, all four feeds remain paused,
the bot still runs the recorded old image ID, and its live Watchtower label is
false. Never print `.env` values. Stop if any assertion differs; do not pull or
recreate the new image.

- [ ] **Step 4: Restore the VŠB bot to the normal PROD image path if it is still migration-pinned**

If inspection still shows `kashek420/vsb_bot:homepl-20260808`, edit only `/opt/VSB_BOT/docker-compose.yml` so the bot service uses `kashek420/vsb_bot:PROD` and the existing Watchtower opt-in label. Preserve networks, mounts, environment, ports, and all other services. Render `docker compose config` and verify the diff before recreation.

If it already uses `:PROD`, do not rewrite the compose file.

- [ ] **Step 5: Pull and recreate only the VŠB bot service**

On Contabo:

```bash
cd /opt/VSB_BOT
sha_tag="${DAILY18_SHA:0:7}"
docker pull "kashek420/vsb_bot:${sha_tag}"
docker pull kashek420/vsb_bot:PROD
test "$(docker image inspect "kashek420/vsb_bot:${sha_tag}" --format '{{.Id}}')" = \
     "$(docker image inspect kashek420/vsb_bot:PROD --format '{{.Id}}')"
docker compose -f docker-compose.yml -f daily18-rollout-<timestamp>.override.yml up -d --no-deps bot
```

Pass the full reviewed `$daily18Sha` to the remote shell as `DAILY18_SHA`
without putting it in `.env`. Expected: the immutable seven-character SHA tag
built by CI and mutable `PROD` resolve to the identical platform image ID before
recreation; `vsb_bot-bot-1` is then recreated from that exact
`kashek420/vsb_bot:PROD` image. No HomePL or unrelated Contabo container changes
state.

Rollback trigger: any schema/startup/login/command failure, safety-policy probe
failure, repeated runtime exception, or inability to verify the exact image.
Rollback with the saved base compose plus rollback override and
`docker compose ... up -d --no-deps bot`, verify the old image ID/login, and keep
Daily18 paused. Additive tables stay in place for the old code to ignore. Report
the trigger and stop live interactions.

- [ ] **Step 6: Verify exact image, schema convergence, login, and command registration**

On Contabo:

```bash
docker inspect vsb_bot-bot-1 --format 'image={{.Config.Image}} id={{.Image}} started={{.State.StartedAt}}'
docker logs vsb_bot-bot-1 --since 10m 2>&1 | tail -n 250
```

Required evidence:

- running config is `kashek420/vsb_bot:PROD`; its image ID equals both the freshly
  pulled `PROD` tag and the immutable short-SHA tag derived from `$daily18Sha`;
- logs show database/schema startup without error, persistent view registration, Discord login/ready, and command sync;
- PostgreSQL columns, checks, FKs, permanent source unique index and other indexes match the design for posts, votes, submissions and learning state;
- registered `/daily18` subcommands include `preview`, `post_now`, `submit`, `queue`, `review`, `algorithm`, and the existing controls;
- no Daily18 traceback, Useless Facts call, AI translation call, or repeated HTTP 4xx/5xx;
- the other Contabo services remain healthy.

Before any live vote/submission probe, add data dumps of the four new Daily18
tables to the Step 0 backup directory. Keep the rollout override/Watchtower
disable and all feed pauses in place until the controlled interaction step.

- [ ] **Step 7: Run a read-only live selector probe inside the deployed image**

Use `docker exec` with a short Python invocation that imports `REDGIFS_POLICIES`, rating/submission pure helpers and `Daily18Service`, selects one candidate for each of `holka`, `kluk`, and `sranda` with empty preview-only seen sets, retrieves one Wikimedia fact, parses representative allowlisted submission URLs, and evaluates neutral/extreme learning fixtures. Print only feed, selected query, RedGIFs ID, normalized tags, rejection counts, full fact text length, source host, canonical source kind, and bounded multipliers; do not print media URLs or tokens.

Required evidence:

- all three feeds return only their approved query/tag combinations;
- no chosen candidate has age/consent/extreme tags;
- the fact is complete, Czech, under 1024 formatted characters, and points to `cs.wikipedia.org`;
- URL lookalikes/non-HTTPS fail and canonical allowlisted sources pass;
- extreme synthetic vote aggregates remain inside query/tag clamps and do not alter hard gates;
- the probe performs no DB writes and sends no Discord message.

- [ ] **Step 8: Verify commands, submission moderation, rating, and one actual post**

Restore the recorded pause state only for the feed needed by the controlled test;
keep all other feeds paused until verification is complete. Through an
authenticated Discord client in the exact target NSFW channels, invoke
`/daily18 preview` for all three RedGIFs feeds and confirm query, normalized tags,
source and full fact link. Submit one currently valid globally-unseen candidate
URL in its matching channel, verify it appears pending, approve it as an
administrator, and publish it exactly once with
`/daily18 post_now source:queue`. Then press `👍`, refresh/re-read the message,
press `👍` again to prove toggle removal, and finally leave one deliberate vote.
Use `/daily18 algorithm` before and after only to verify transparency; do not
manufacture enough votes to influence production learning.

Query Discord and PostgreSQL read-only after the interactions and verify:

- one new bot message only;
- expected feed title and next consecutive order;
- source creator/page link;
- complete `💡 Věděli jste?` field with a clickable Wikipedia link;
- no unapproved or blocked tags;
- persistent `👍`/`👎` components and the displayed aggregate survive a bot restart;
- the submission moved `pending → approved → used` with reviewer, submitter and the same message ID;
- DB `daily18_state`, `daily18_posts`, `daily18_votes`, media/fact seen keys and queue row all match that Discord message;
- `/daily18 algorithm` shows bounded base/effective weights and no voter identities.

- [ ] **Step 9: Observe one restart and close the rollback window**

Remove the rollout override from the compose invocation so the original
Watchtower label is restored only now; restore all four recorded pause states,
recreate/restart only `vsb_bot-bot-1`, and verify it
logs in once, does not duplicate today's automatic post, the existing message
buttons still respond, and `/daily18 status` plus `/daily18 algorithm` retain
state. Keep the timestamped compose/table backup, rollback override and immutable
rollback image until the next scheduled Daily18 cycle succeeds; then report
their paths and retention choice to the user.

---

## Plan Self-Review Checklist

- Spec sections covered: exact RedGIFs rules (Tasks 1–2), Wikimedia facts (Tasks 3–4), global dedup/ordering (Task 5), locked send lifecycle (Task 6), diagnostics/preview (Task 7), ratings/post ledger (Task 8), submissions/moderation/fairness (Task 9), bounded learning/freeze/transparency (Task 10), verification (Task 11), and CI/deployment/live proof (Task 12).
- No task changes automatic anime/Hentai selection, schedule, GIF conversion, or channels; rating and approved same-provider submission paths are isolated additions.
- Types are consistent across tasks: `RedgifsMedia`, `SelectionDiagnostics`, `DailyFact`, `PreparedDailyPost`, `VoteSummary`, `LearningProfile`, `SubmissionSource`, and `SubmissionRecord`.
- Post/order/dedup and submission consumption mutate only in `zapis_uspesny_post()` after `channel.send()` returns a message ID; votes and moderator decisions use their own atomic, idempotent transitions.
- Live network and Discord use occur only in Task 12, never in unit tests.
