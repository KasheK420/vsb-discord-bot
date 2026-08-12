# Daily18 Animated Rating Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep every attachment-backed Daily18 GIF rendered exactly once while exposing authoritative live vote totals through restart-safe button labels.

**Architecture:** `Daily18RatingView` gains optional summary labels without changing either persistent custom ID. GIF sends omit the dynamic rating embed field, and GIF vote refreshes PATCH only message components; static images retain the existing named-field embed refresh. A separately approved production operation repairs only the already-duplicated `Holka dne #10` after the reviewed build is deployed.

**Tech Stack:** Python 3.12, discord.py, asyncio, pytest/pytest-asyncio, PostgreSQL-backed `VoteSummary`, Ruff, mypy, Black, isort, pre-commit, Docker Compose, GitHub Actions.

## Global Constraints

- Use strict TDD: witness each new contract fail against `31d7cab` before production code changes.
- Preserve `daily18:vote:up` and `daily18:vote:down`, `timeout=None`, and the single global persistent fallback view.
- Never edit `embed`, `embeds`, `attachments`, `file`, or `files` while refreshing an attachment-backed GIF.
- Never read, download, reupload, delete, or externally host media during a vote.
- Static JPG attachments, external anime images, and RedGIFs posters retain the existing embed rating field behavior.
- Preserve defer-first, scope, eligibility, cooldown, toggle, per-message locking, coalescing, retry, cancellation, and unload-drain behavior.
- The database `VoteSummary` is authoritative; labels are output only and are never parsed back.
- Keep all four production feeds paused and Watchtower disabled through the existing rollout override.
- Do not edit the live `#10` message without confirmation immediately before that representational action.

---

### Task 1: Summary-labelled persistent rating view

**Files:**
- Modify: `bot/utils/daily18_components.py:18-58`
- Modify: `tests/test_daily18_components.py:1-55`

**Interfaces:**
- Consumes: `VoteSummary(likes: int, dislikes: int)` and the existing async `VoteCallback`.
- Produces: `Daily18RatingView(vote_callback: VoteCallback, summary: VoteSummary | None = None)` with unchanged static custom IDs and optional decimal count labels.

- [ ] **Step 1: Write the failing labelled-view tests**

Add tests that retain the existing restart test and assert both output and callbacks:

```python
def test_summary_view_keeps_static_ids_and_exposes_authoritative_counts():
    view = Daily18RatingView(AsyncMock(), VoteSummary(12, 3))

    assert [item.custom_id for item in view.children] == [
        VOTE_UP_CUSTOM_ID,
        VOTE_DOWN_CUSTOM_ID,
    ]
    assert [item.emoji.name for item in view.children] == ["👍", "👎"]
    assert [item.label for item in view.children] == ["12", "3"]


def test_global_fallback_view_remains_label_free():
    view = Daily18RatingView(AsyncMock())
    assert [item.label for item in view.children] == [None, None]
```

Extend the callback test to construct a summary-labelled view and retain the exact `(interaction, 1)` and `(interaction, -1)` assertions.

- [ ] **Step 2: Run the focused RED test**

Run from the feature worktree:

```powershell
$py = 'C:\Users\major\OneDrive\Dokumenty\GitHub\py_VSB_Discord_Moderation_BOT\.venv\Scripts\python.exe'
& $py -m pytest tests/test_daily18_components.py -q
```

Expected: the new constructor calls fail because `Daily18RatingView` does not accept `summary`, or labels remain `None`.

- [ ] **Step 3: Implement the minimal view contract**

Extend the button and view constructors without changing IDs, styles, or callbacks:

```python
class _Daily18VoteButton(discord.ui.Button):
    def __init__(
        self,
        *,
        vote: int,
        custom_id: str,
        emoji: str,
        style: discord.ButtonStyle,
        vote_callback: VoteCallback,
        label: str | None = None,
    ) -> None:
        super().__init__(
            custom_id=custom_id,
            emoji=emoji,
            label=label,
            style=style,
        )
        self._vote = validate_vote(vote)
        self._vote_callback = vote_callback


class Daily18RatingView(discord.ui.View):
    def __init__(
        self,
        vote_callback: VoteCallback,
        summary: VoteSummary | None = None,
    ) -> None:
        super().__init__(timeout=None)
        labels = (None, None) if summary is None else (str(summary.likes), str(summary.dislikes))
        self.add_item(
            _Daily18VoteButton(
                vote=1,
                custom_id=VOTE_UP_CUSTOM_ID,
                emoji="👍",
                label=labels[0],
                style=discord.ButtonStyle.success,
                vote_callback=vote_callback,
            )
        )
        self.add_item(
            _Daily18VoteButton(
                vote=-1,
                custom_id=VOTE_DOWN_CUSTOM_ID,
                emoji="👎",
                label=labels[1],
                style=discord.ButtonStyle.danger,
                vote_callback=vote_callback,
            )
        )
```

Use the existing `VoteSummary` validation; do not coerce mappings, floats, booleans, or strings.

- [ ] **Step 4: Run GREEN and focused static checks**

```powershell
& $py -m pytest tests/test_daily18_components.py -q
& $py -m ruff check bot/utils/daily18_components.py tests/test_daily18_components.py
& $py -m mypy --follow-imports=skip bot/utils/daily18_components.py
```

Expected: all component tests and both static checks pass.

- [ ] **Step 5: Commit Task 1**

```powershell
git -c safe.directory="$PWD" add bot/utils/daily18_components.py tests/test_daily18_components.py
git -c safe.directory="$PWD" diff --cached --check
git -c safe.directory="$PWD" commit -m "feat: show daily18 counts on rating buttons"
```

---

### Task 2: GIF send payload and bounded animation classification

**Files:**
- Modify: `bot/cogs/daily18_cog.py:108-209,570-686,960-975`
- Modify: `tests/test_daily18_cog.py:1700-2000,2038-2070`

**Interfaces:**
- Consumes: `Daily18RatingView(..., summary=VoteSummary(0, 0))`, Discord `Attachment`/`File` filename and content type metadata.
- Produces: `_has_daily18_gif_attachment(attachments: Iterable[object]) -> bool` and `_payload_has_daily18_gif(payload: Mapping[str, object]) -> bool`; GIF send payloads have no `Hodnocení` field and have labelled buttons.

- [ ] **Step 1: Write failing classifier and send-payload tests**

Add pure classifier cases:

```python
@pytest.mark.parametrize(
    ("attachments", "expected"),
    [
        ([_rating_attachment(filename="holka.gif", content_type="image/gif")], True),
        ([_rating_attachment(filename="holka.GIF", content_type="image/gif")], True),
        ([_rating_attachment(filename="holka.jpg", content_type="image/jpeg")], False),
        ([_rating_attachment(filename="holka.gif", content_type="image/jpeg")], False),
        ([SimpleNamespace(filename=None, content_type="image/gif")], False),
        ([_rating_attachment(), _rating_attachment(attachment_id=100)], True),
    ],
)
def test_daily18_gif_classifier_is_bounded_and_fails_toward_no_media_edit(attachments, expected):
    assert modul._has_daily18_gif_attachment(attachments) is expected
```

Add a real `posli()` payload test with `stahni_redgifs` and `video_na_gif` returning bytes:

```python
assert "Hodnocení" not in [field.name for field in sent["embed"].fields]
assert sent["file"].filename == "holka.gif"
assert [item.label for item in sent["view"].children] == ["0", "0"]
assert [item.custom_id for item in sent["view"].children] == [
    VOTE_UP_CUSTOM_ID,
    VOTE_DOWN_CUSTOM_ID,
]
```

Add parallel cases proving a JPG validated submission and poster fallback still contain `Hodnocení` and use a label-free view.

- [ ] **Step 2: Run the focused RED tests**

```powershell
& $py -m pytest tests/test_daily18_cog.py -q -k "gif_classifier or gif_send or jpg_submission_rating or poster_rating"
```

Expected: classifier imports fail, GIF embeds still contain `Hodnocení`, and GIF views have no count labels.

- [ ] **Step 3: Implement bounded helpers and branch-local rating fields**

Add helpers near the existing attachment helpers:

```python
def _has_daily18_gif_attachment(attachments: Iterable[object]) -> bool:
    for attachment in attachments:
        filename = getattr(attachment, "filename", None)
        content_type = getattr(attachment, "content_type", None)
        if (
            isinstance(filename, str)
            and PurePosixPath(filename).suffix.casefold() == ".gif"
            and content_type == "image/gif"
        ):
            return True
    return False


def _payload_has_daily18_gif(payload: Mapping[str, object]) -> bool:
    file = payload.get("file")
    filename = getattr(file, "filename", None)
    return isinstance(filename, str) and PurePosixPath(filename).suffix.casefold() == ".gif"
```

Import `Iterable` and `Mapping` from `collections.abc` and `PurePosixPath` from
`pathlib`. Keep the classifier O(number of attachments) and do not inspect URLs or
bytes.

Refactor `_ozdob()` so each static branch adds the current rating field, while a
generated or validated GIF branch does not. After `_ozdob()` returns, choose the
send view explicitly:

```python
initial_summary = VoteSummary(0, 0) if _payload_has_daily18_gif(payload) else None
payload["view"] = Daily18RatingView(self._handle_rating_vote, initial_summary)
```

- [ ] **Step 4: Run GREEN plus all send-payload tests**

```powershell
& $py -m pytest tests/test_daily18_cog.py -q -k "payload or ozdob or gif or rating_view"
& $py -m ruff check bot/cogs/daily18_cog.py tests/test_daily18_cog.py
```

Expected: all selected tests pass; existing exact channel/send/ledger contracts remain green.

- [ ] **Step 5: Commit Task 2**

```powershell
git -c safe.directory="$PWD" add bot/cogs/daily18_cog.py tests/test_daily18_cog.py
git -c safe.directory="$PWD" diff --cached --check
git -c safe.directory="$PWD" commit -m "fix: keep daily18 gif rating outside embed"
```

---

### Task 3: Component-only GIF refresh and restart-safe cleanup

**Files:**
- Modify: `bot/cogs/daily18_cog.py:1058-1105`
- Modify: `tests/test_daily18_cog.py:1760-2000,2280-2340`

**Interfaces:**
- Consumes: `_has_daily18_gif_attachment()`, `Daily18RatingView(callback, summary)`, the existing `_rating_dirty` coalescing registry, and authoritative `VoteSummary` values.
- Produces: view-only GIF PATCHes and unchanged static embed refreshes, with no transient per-message view retained after success, failure, cancellation, or reload.

- [ ] **Step 1: Replace the Task 14 expectation with failing view-only tests**

For hydrated CDN and original `attachment://` GIF messages, assert:

```python
cog._schedule_rating_edit(message.id, message, VoteSummary(3, 1))
await asyncio.sleep(0.1)

message.edit.assert_awaited_once()
assert set(message.edit.await_args.kwargs) == {"view"}
view = message.edit.await_args.kwargs["view"]
assert [item.label for item in view.children] == ["3", "1"]
assert [item.custom_id for item in view.children] == [
    VOTE_UP_CUSTOM_ID,
    VOTE_DOWN_CUSTOM_ID,
]
assert attachment.read.await_count == 0
assert view.is_finished()
```

Add an ambiguous two-GIF case with the same view-only assertion. Add JPG and
external-image cases that retain the current `embed`/`attachments` and `embed`-only
argument sets respectively.

Add a small raising edit fake that records its received view and raises
`RuntimeError("discord edit failed")`; assert the received view is stopped and the
existing error logger is called with the message ID. Add a cancellation fake that
stores the view, sets an `edit_started` event, waits on an `edit_release` event,
cancels the scheduled flush task, and asserts the stored view is stopped while
`CancelledError` propagates.

Use a real `discord.ui.view.ViewStore` to prove that adding the transient view for a
message and then stopping it leaves only the global `{None: ...}` fallback route.

- [ ] **Step 2: Run the focused RED tests**

```powershell
& $py -m pytest tests/test_daily18_cog.py -q -k "hydrated_gif or attachment_gif or ambiguous_gif or transient_view or soubezne_hlasy"
```

Expected: current code sends `embed` plus `attachments`, retains the dynamic field,
and has no transient view cleanup contract.

- [ ] **Step 3: Implement the view-only GIF branch**

Branch before the current `message.embeds` requirement:

```python
message, summary = dirty
if _has_daily18_gif_attachment(message.attachments):
    updated_view = Daily18RatingView(self._handle_rating_vote, summary)
    try:
        await message.edit(view=updated_view)
    finally:
        updated_view.stop()
    return

if not message.embeds:
    raise ValueError("Daily18 zpráva nemá embed")
```

Leave the current static `replace_rating_field()` and exact attachment matching path
below it. Do not catch cancellation in the inner branch; its `finally` must stop the
view and the existing outer `except asyncio.CancelledError: raise` must propagate it.

- [ ] **Step 4: Run focused and complete component/cog GREEN suites**

```powershell
& $py -m pytest tests/test_daily18_components.py tests/test_daily18_cog.py -q
```

Expected: all tests pass, including lifecycle unload, coalescing, cooldown, static
attachment, and real ViewStore regressions.

- [ ] **Step 5: Commit Task 3**

```powershell
git -c safe.directory="$PWD" add bot/cogs/daily18_cog.py tests/test_daily18_cog.py
git -c safe.directory="$PWD" diff --cached --check
git -c safe.directory="$PWD" commit -m "fix: refresh animated daily18 ratings via components"
```

---

### Task 4: Independent review and complete verification

**Files:**
- Review: `bot/utils/daily18_components.py`
- Review: `bot/cogs/daily18_cog.py`
- Review: `tests/test_daily18_components.py`
- Review: `tests/test_daily18_cog.py`
- Create ignored evidence: `.superpowers/sdd/2026-08-12-daily18-animated-rating/task-4-report.md`

**Interfaces:**
- Consumes: focused commits from Tasks 1-3.
- Produces: reviewer verdict with no open Critical/Important findings and fresh local gate evidence.

- [ ] **Step 1: Run the complete Daily18 slice**

```powershell
$env:DAILY18_HOUR = '0'
& $py -m pytest tests/test_daily18_redgifs.py tests/test_daily18_facts.py tests/test_daily18_rating.py tests/test_daily18_submissions.py tests/test_daily18_components.py tests/test_daily18_service.py tests/test_daily18_queries.py tests/test_daily18_cog.py tests/test_daily18_logic.py -q
```

Expected: all selected tests pass; only previously documented warnings are allowed.

- [ ] **Step 2: Run the complete non-integration suite**

```powershell
& $py -m pytest -m "not integration" -q
```

Expected: all tests pass.

- [ ] **Step 3: Run required static and repository gates**

```powershell
& $py -m black . --check --diff
& $py -m isort . --check-only --diff
& $py -m ruff check bot/cogs/daily18_cog.py bot/utils/daily18_components.py tests/test_daily18_cog.py tests/test_daily18_components.py
& $py -m mypy bot/cogs/daily18_cog.py bot/utils/daily18_components.py bot/utils/daily18_rating.py bot/utils/daily18_redgifs.py bot/utils/daily18_facts.py bot/services/daily18_service.py bot/database/queries/daily18_queries.py bot/utils/daily18_submissions.py
& $py -m pre_commit run --all-files
git -c safe.directory="$PWD" diff --check
```

Expected: every required command exits 0. Record any global advisory debt separately
without weakening the targeted required gates.

- [ ] **Step 4: Request two-stage independent review**

Provide the reviewer the design, plan, base `31d7cab`, complete commit range, and the
live round-2 diagnostic. The reviewer must check spec compliance first, then code
quality, especially component routing, stopped transient views, cancellation,
ambiguous attachments, static-image regression, and whether any GIF path still edits
media.

- [ ] **Step 5: Fix each validated finding with a witnessed RED/GREEN cycle**

For every Critical or Important finding, add the smallest failing regression, run it
against the reviewed commit, implement the minimal fix, rerun focused/Daily18/full
gates, and create a separate fix commit. Do not waive a finding because production is
paused.

- [ ] **Step 6: Write the ignored Task 15 report**

Record base/final SHAs, RED outputs, focused/full/static evidence, reviewer verdict,
known limitations, deployment prerequisites, and the explicit boundary that no live
message has yet been edited. Confirm the report remains ignored and the tracked
worktree is clean.

---

### Task 5: CI, exact-image deployment, and controlled `#10` remediation

**Files:**
- Read only before approval: GitHub Actions, Docker registry metadata, Contabo Compose/runtime, PostgreSQL Daily18 rows, Discord message metadata.
- Mutate after gates: only `vsb_bot-bot-1` through the existing base Compose plus Watchtower-off rollout override.
- Mutate after immediate confirmation: only the exact Discord `Holka dne #10` message.

**Interfaces:**
- Consumes: reviewed final SHA, immutable rollback tag/override, root-only backup, paused production feeds, exact registry digest.
- Produces: exact deployed image, clean startup/schema/data/non-target fingerprints, and after confirmation one non-duplicated legacy GIF message with DB-authoritative buttons.

- [ ] **Step 1: Push the reviewed SHA and require all fresh workflows**

Push only the reviewed branch/main according to the existing release path. Require
fresh success for PostgreSQL 15 integration, tests, pre-commit, format, required
Daily18 Ruff, required Daily18 mypy, and build/push on that exact SHA. Stop on any
failure.

- [ ] **Step 2: Revalidate rollback and production hold**

Read-only prove: backup directory `0700`, artifacts `0600`, immutable rollback tag
points to the old image, rollback override includes `pull_policy: never`, rollout
override keeps Watchtower false, bot is healthy, all four feeds are paused, and
non-target containers are unchanged.

- [ ] **Step 3: Deploy only the exact reviewed bot image**

Resolve the SHA and `PROD` tags to the same registry digest, pull, and recreate only
the bot using base Compose plus the rollout override with `--no-deps --force-recreate`.
Verify exact local image/digest, restart count 0, Watchtower false, one DB-ready, one
Daily18Cog load, one login, 39-command sync, persistent view registration, and zero
Daily18 tracebacks/repeated HTTP failures.

- [ ] **Step 4: Prove no deployment drift**

Compare pre/post normalized six-table data, schema/OID fingerprints, all 15 non-target
container identities/status/images, and paused feed state. Any unexplained drift is a
rollback trigger.

- [ ] **Step 5: Request immediate confirmation for the exact `#10` edit**

State the exact effects without exposing media URLs: preserve message ID, attachment,
metadata, ledger, votes, and counts; remove only the embed image and stale rating
field; set count-labelled buttons. Do not proceed without the user's reply.

- [ ] **Step 6: Perform and verify the one-time remediation**

Inside a read-only database snapshot first verify exact guild/channel/message scope,
current `VoteSummary`, one GIF attachment, and ledger identity. Edit only `#10`, retain
the existing attachment list, remove image and named rating field from the cloned
embed, and install `Daily18RatingView` labels from the database aggregate. Stop the
transient local view after the API call.

Read back Discord and PostgreSQL: exactly one GIF visual, one attachment, one metadata
embed without `Hodnocení`, two buttons with exact counts and static IDs, unchanged
message ID/post/votes/state/seen/submission rows, and no error logs. Restart only the
bot while feeds remain paused, then verify persistent button routing metadata without
casting another vote.

- [ ] **Step 7: Preserve the timed feed-restoration boundary**

Do not unpause feeds after 08:00. Retain rollback artifacts until a separate pre-08:00
restore/restart and the following normal 08:00 cycle complete without duplicate posts.
