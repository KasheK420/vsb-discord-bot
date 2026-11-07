# Clanker: price watches, direct Claude and reply styles

Local implementation, not a deployment. No production credentials are included.

## Price watches

The bot seeds Monster (`/sleva/energeticky-napoj-monster-energy`) and Kofola
(`/sleva/kofola`). The guild-scoped `price_watch` configuration is registered
with BotConfigService and mirrored as `effective.price_watch` for the existing
web control contract. Defaults: Ostrava (`9413950`), six-hour checks, general
channel `631134273662877696`, Monster 0.5 l up to CZK 27 or Kofola up to CZK 12/l,
OR a documented source discount of at least 30%, OR a 20% drop against observed
history. The two percentages and both prices are configurable independently.

Advertised percentages without an actual reference price remain visible but
do not independently trigger automatic alerts. History requires seven distinct
prior days in the previous 30 days; only fresh, currently valid observations
count. Missing days are not backfilled, and this is observed promotional-price
history, not a claim about all retail prices. Different variants, membership
conditions, shops and packages are not conflated. Known assorted-flavour offers
are labelled as such; genuinely unknown variants/conditions block auto alerts.

The upstream `kupiapi` dependency is pinned to an immutable commit archive.
The adapter normalizes current HTML for its parser and bounds downloads and
the parser subprocess separately. A source failure is unavailable/stale data,
not a successful empty list. Persistent snapshots retain their last success
time; inferred campaign starts are displayed as "valid until" only.

### Commands

- `/prices overview [product] [page]`: paginated private view of every visible
  product/offer, including locality, membership conditions and data freshness.
- `/prices watch product [limit] [unit] [drop_percent] [reference]`:
  personal DM watch; price OR percentage. Reference is `kupi`, `historie` or
  `oboji` and mandatory when specifying a percentage. At most five watches.
- `/prices mine`, `/prices cancel id`: manage only your own subscriptions.
- `/prices add url [limit] [unit] [drop_percent] [reference] [public]`:
  VIP/allowed roles/admins can paste an exact Kupi product URL, set price OR
  percentage limits and immediately activate a personal DM watch. Percentage
  reference is mandatory when specifying a percentage. Admin-only `public:true`
  creates/updates a shared watch in the configured general channel, without
  also creating a personal DM subscription. Shared builtin Monster/Kofola rules
  stay under `/prices-admin settings`; personal limits can differ independently.
  Omitting both limits uses Monster/Kofola defaults for those two products, or
  the configured source/history percentage thresholds for a custom product.
  The command fetches and evaluates current offers immediately and returns a
  private confirmation embed; recurring alerts begin at the next scheduled
  check. This preview does not consume a notification's delivery claim.
  A source failure leaves the watch unchanged. Product, active subscription
  and first snapshot are stored in one transaction. Repeating an existing URL
  updates the watch; public URLs are reused across admins. The guild product
  lock and user watch lock protect quotas under concurrent commands, including
  rollback when a new private product would exceed the five-watch limit.
- `/prices-admin settings`: admin config; specifying a role toggles that role in
  the allowlist. A VIP role ID of 0 grants nobody access.
- `/prices-admin share`: admin promotion of a custom product with public rules.
- `/prices-admin delivery`: admin visibility into uncertain sends requiring review.

No private subscription is exposed through autocomplete/listing or redirected
to a public channel when DMs fail. Delivery checks current guild membership.
The public digest is at most one message per refresh with up to 8 offers and
bounded total embed size; omitted offers remain eligible next time. All price
messages explicitly disable mentions and preserve the existing channel guard.

### Brand words in chat

Ordinary messages containing whole words `monster` or `kofola` (including common
Czech case forms, case insensitive) request a price embed in the same guild
channel or thread. Both brands share one embed and at most one approved GIF.
This read-only preview includes up to three active offers per brand, ordered
by comparable litre price, even when no automatic alert threshold is met.
Every offer still states its package price, volume, shop, validity and club
conditions. No subscription or delivery claim is created.

Recent successful snapshots are reused up to the configured check interval;
missing/stale/error snapshots refresh only the requested public builtin.
Concurrent lookups share a per-product lock and failed sources have a 60s
backoff. Empty success and source failure have different visible states.
Retained active offers after an outage are explicitly labelled older data and
show the actual last successful check time. Private/custom product records are
never selected through a brand trigger. Offers from a different locality are
refreshed or excluded; snapshots with no offers have no locality metadata and
retain the existing cache TTL until the next regular refresh.

Cooldowns are process-local: 10 minutes per product/channel and 30 seconds per
user across channels. Bot/webhook/system messages, DMs, other guilds, code,
quotes, URLs and prefix commands do not trigger a response. Existing honeypot
and parent-thread guards, channel visibility, embed/send permissions and thread
archive/lock state are respected. Replies suppress mentions and remain in the
origin channel; a send failure never redirects to DM or general.

The AI mention listener delegates matching messages to the price cog before
acquiring an AI service or charging quota. A bounded reservation keyed by
message ID prevents duplicate replies when both gateway listeners run in either
order. Brand replies make no inference request and remain usable without AI
credit. Disabling price watching also disables these triggers.

### Approved GIF thumbnails

Each public/DM digest may contain one random GIF thumbnail in its top-right
corner. Only the reviewed Monster monkey/Pusheen/Stewie and Kofola bottle/retro
collage pools are eligible. A mixed digest chooses one of the brands actually
included in the successfully claimed offers; omitted or already-delivered
offers cannot influence the GIF. Custom unrelated products have no drink GIF.

The existing GifClient and `klipy_*` configuration are reused. No new search
is performed for each notification: the user-approved CDN URLs are the pool.
The client checks the chosen public GIF with a bounded HEAD request (no API
key, downloads or redirects). Missing configuration, unavailable/non-GIF media,
errors and timeout all send the original message without a thumbnail. The
client has a 2.5s limit and the caller a 3s outer deadline; price fields, cw
recovery markers, mention policy and delivery state are unchanged.

`price_deliveries` persists campaign minimum and per-recipient delivery state.
A 26→27→26→25 price sequence only announces 26 and 25 within the same campaign.
Unknown transport outcomes are retained as uncertain rather than resent.
Expired claims are checked against a bounded recent Discord history using
bot-authored delivery markers. Unverified sends remain in admin review; a
rotating review timestamp prevents the oldest 50 from starving newer records.

## Claude and cost control

See `.env.example` for environment names. Sonnet 5.5/high is normal chat;
Opus 5.5/medium is an explicitly authorized complex request; Haiku 5.5/high
handles intent, short extraction, moderation assistance, memory, welcome and
deal lines. Direct Anthropic Messages API; no third-party proxy.

Shared cost envelope 200 USD: Claude 190 and Groq 10. Persistent atomic
reservations include pending/uncertain attempts, token limits and cache costs.
Provider errors never print credentials or full provider error bodies.
Groq fallback uses the priced and account-validated GPT-OSS 120B/20B allowlist.
Never purchase/auto-reload credits. When the shared budget is unavailable or
exhausted, paid inference stops; deterministic price watching continues.

Use the existing AI administration commands to inspect actual provider,
fallback and cost status. Do not mistake a configured model name or mock
provider test for actual account access. Verify workspace scope, model access
and credit renewal date separately before activation. A token pasted into
chat must be replaced and placed in the server secret store.

## Styles and Hall of Fame

Hall of Fame publishing is disabled by default (`HALL_OF_FAME_ENABLED=false`)
at listener, qualification and direct-post boundaries. The history and
read-only `/hof top` remain. No historical messages or database rows are deleted.

`/ai styl` chooses natural classmate, dry humour, concise, technical debugger,
explicit light self-roast or off. Preference is scoped to guild/user for the
current bot session. Retired roleplay falls back to classmate. Serious and
sensitive subjects override humour; style off suppresses random GIFs too.

## Validation and rollout

Unit tests use public HTML fixtures and synthetic provider responses. Separate
PostgreSQL integration tests exercise real schema, concurrency, delivery claims
and budget reservations. A local real-HTTP synthetic AI test covers Claude
credit failure→Groq model validation→reservation→answer→settlement.
Actual Kupi read-only smoke is separate from fixture tests. Real Anthropic
account access, Discord delivery and production activation must be verified in
the deployment stage; this change does not deploy or publish messages.

Before activation: record the running image digest/source revision, back up
the relevant DB/config, install only this bot's candidate image, configure the
new secret and verified credit cycle, inspect pending first price digests,
then verify routes/commands/delivery/provider readback. Keep the previous image
for rollback; schema additions are additive. No other service on the production host needs
to be recreated or restarted.
