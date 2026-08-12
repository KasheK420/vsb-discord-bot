# Daily18 animated-media rating design

## Problem

Daily18 uploads generated GIFs and references them from a classic Discord embed.
After a vote, Discord returns the hydrated embed image as a signed CDN URL. Even
when the bot restores `attachment://<filename>` and retains the attachment in the
rating PATCH, Discord represents an explicit animated attachment both as the rich
embed image and as a standalone attachment. The client therefore renders the same
GIF twice. Static external images and posters do not have this behavior.

Production evidence rules out a stale deployment, two messages, two uploads, and
an unmatched attachment. The post-deployment vote and message edit occurred about
296 ms apart, and the resulting message contains exactly one animated attachment
and one embed image with the same attachment identity.

## Desired behavior

- Every Daily18 GIF or video-derived GIF is shown exactly once.
- Voting remains persistent across bot restarts and keeps the current toggle,
  eligibility, cooldown, scope, coalescing, and database-authoritative semantics.
- Live totals remain visible without editing an animated media embed.
- Static images and poster fallbacks retain the existing embed rating field.
- No media is downloaded, reuploaded, deleted, or externally hosted during a vote.

## Chosen design

### Animated Daily18 posts

New attachment-backed GIF posts omit the dynamic `Hodnocení` embed field. Their
two existing buttons keep the stable custom IDs `daily18:vote:up` and
`daily18:vote:down`; the button emoji stay unchanged and their labels display the
authoritative counts. A zero-vote post therefore appears as `👍 0` and `👎 0`.

After a vote, the database transaction remains unchanged. The coalesced display
refresh creates a transient `Daily18RatingView` from the latest `VoteSummary` and
calls only:

```python
await message.edit(view=updated_view)
```

It does not include `embed`, `embeds`, `attachments`, `file`, or `files`. The
transient view is stopped after either success or failure so discord.py does not
retain a per-message route. The one global persistent view registered during
`cog_load()` remains the restart-safe fallback for both static and animated posts.

An interaction message is classified as attachment-backed animated media when it
contains at least one bounded, valid Daily18 GIF attachment (`.gif` filename and
`image/gif` content type). Ambiguity fails toward component-only editing because
not touching media is safer than recreating the duplicate-render bug. No arbitrary
external URL or non-GIF attachment activates this path.

### Static images and poster fallbacks

JPG attachments, external anime images, and RedGIFs poster fallbacks keep the
existing named `Hodnocení` field. Their coalesced refresh continues to clone the
embed and replace only that field. The existing safe attachment matching remains
for static uploaded images; external images remain embed-only.

### Existing `Holka dne #10`

Component-only edits prevent future corruption but cannot undo a message that
Discord already stores in the duplicated animated state. After the new build is
deployed and verified, a one-time targeted edit will:

1. confirm the exact guild, channel, message, ledger row, GIF attachment, and
   current database aggregate;
2. retain the existing attachment and message ID;
3. remove only the embed image and stale `Hodnocení` field;
4. retain all metadata, fact, source link, footer, votes, and ledger data;
5. install count-labelled buttons from the current aggregate.

The result is one standalone GIF plus its metadata embed and live rating buttons.
This is a Discord representational action and requires confirmation immediately
before execution. A delete/repost is explicitly out of scope because it would
change the message ID and require risky ledger, state, and vote migration.

## Component and lifecycle boundaries

- `Daily18RatingView` accepts an optional `VoteSummary`. Without it, buttons retain
  their current label-free form. With it, labels contain only bounded integer
  counts while callbacks and custom IDs remain identical.
- Send payload construction chooses the labelled view only for a generated or
  validated GIF attachment and removes the dynamic embed rating field only there.
- `_flush_rating_edit()` chooses component-only editing from the fetched message's
  attachment metadata, not from user-controlled text or URLs.
- A transient view is always stopped in `finally`, including HTTP errors and task
  cancellation. Dirty-update retry behavior and unload draining remain intact.
- The database aggregate remains authoritative; no count is inferred from a button
  label or an embed.

## Failure handling

- Database failures keep the existing fail-closed interaction response and never
  fabricate totals.
- A component edit failure is logged and retried by a later vote/refresh exactly
  like the current embed edit failure.
- Missing or malformed GIF metadata never causes an attachment read or upload.
- For a clearly valid GIF attachment, media is never PATCHed even when attachment
  identity is ambiguous.
- Existing messages with the old rating field are not automatically rewritten in
  bulk; only the explicitly verified `#10` is remediated.

## TDD and verification

Tests must prove, in order:

1. a summary-labelled view preserves both static custom IDs and callback votes;
2. GIF send payloads omit the embed rating field and begin with button counts 0/0;
3. hydrated CDN and `attachment://` GIF messages issue a view-only edit;
4. the edit contains no embed, attachment, or file arguments and reads no bytes;
5. concurrent votes coalesce to one view edit with the latest database summary;
6. transient views stop after success, HTTP failure, and cancellation;
7. a real `ViewStore` retains only the global fallback after the edit and reload;
8. JPG attachments and external images preserve their existing edit behavior;
9. malformed, unrelated, and ambiguous GIF metadata fails safely without touching
   media;
10. the complete Daily18 and non-integration suites, required Ruff, exact targeted
    mypy, Black, isort, pre-commit, and diff checks pass.

## Rollout

The implementation uses a focused commit and independent review. CI must be green,
including PostgreSQL integration and required Daily18 Ruff/mypy jobs, before the
exact image is deployed. Deployment recreates only the VSB bot, keeps Watchtower
disabled through the active override, and keeps all four feeds paused. Startup,
schema/OID, database-data, and non-target-container fingerprints must remain clean.

After deployment, read-only checks verify the build and message state. Immediately
before the one-time `#10` edit, request confirmation. Then verify exactly one GIF
render, correct button totals, unchanged message ID/ledger/votes, persistent routing
after a bot restart, and no Daily18 errors. Feed restoration remains a separate
timed operation before 08:00 to avoid overdue automatic posts.

## Rejected alternatives

- **Another `attachment://` PATCH variant:** not evidence-backed; omitting the
  attachment array may retain the same duplicated server representation.
- **Components V2 migration:** can provide a single structured media card but is a
  much larger, partly irreversible message-format rewrite and is unnecessary for
  this focused bug.
- **External hosting:** adds storage, retention, security, and availability
  lifecycle merely to support an editable embed.
- **Delete and repost:** changes message identity and risks the existing ledger and
  votes.
