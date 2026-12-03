# Architecture

## Layers

```
bot/
├── main.py            VSBBot: startup, command sync, graceful shutdown
├── cogs/              Discord-facing features (slash commands, listeners, views)
├── services/          Long-lived logic: auth, AI, moderation, logging, health, ...
├── database/
│   ├── database_service.py   asyncpg pool
│   ├── models/               dataclasses for rows
│   └── queries/              SQL per feature, each with an idempotent ensure_schema()
├── utils/             Pure helpers (parsing, rendering, guards, config)
└── config/            Packaged data (moderation rules, lexicons)
```

Cogs talk to services and query classes; services never import cogs. Most
decision logic lives in pure functions under `bot/utils/*_logic.py` so it is
unit-tested without Discord.

## Startup

1. `setup_hook` installs the channel guard (see below) before anything can
   send a message.
2. `init_core_services`: database pool, `CoreSchemaQueries`, embed logger,
   `AuthService`, the aiohttp web server, onboarding.
3. AI and moderation services.
4. Community cogs, each added in isolation so one failing cog cannot stop the
   others. Queue consumers (`WebPanelsCog`, `BotActionsCog`) load last because
   they call into earlier cogs.
5. After login: slash commands are synced to the guild only.

## Verification (VŠB CAS)

1. A member presses **Ověřit se** ("Verify"). The bot creates a random state,
   stores only its HMAC hash (keyed by `CAS_STATE_SECRET`) and replies with a
   personal CAS login URL.
2. The university SSO redirects to `GET /callback?ticket=…&state=…`.
3. The web server ignores crawlers (link previews used to burn single-use
   tickets), validates the state, checks the ticket against
   `/p3/serviceValidate`, and refuses replayed tickets.
4. Attributes decide student vs. teacher; the bot writes `users`,
   `discord_profiles`, `verification_audit` (hashes only) and a CAS attribute
   snapshot, then assigns the role. A missing role is reported, never hidden.

Error pages tell the user whether the problem is on their side, the
university's, or ours, with matching HTTP status codes (400 / 502 / 500).

## Admin tooling integration

The bot was built to be operated by a separate web admin panel (no longer
maintained) that shared the PostgreSQL database; the integration points remain
and work with any tool that follows the contracts. Such a tool never calls the
bot directly for data; it writes rows into queues (`moderation_queue`,
`bot_actions`, `panel_publish_queue`, `bot_config`) that the bot polls. The
optional `POST /internal/nudge` only shortens the poll wait; it carries no
data, is reachable only from the private Docker network, and requires
`BOT_INTERNAL_TOKEN`. See [database-contract.md](database-contract.md)
and [bot-actions-contract.md](bot-actions-contract.md).

## Safety rails

- **Mentions:** every outgoing message uses safe `AllowedMentions`; AI output
  is additionally neutralised (`bot/utils/mention_guard.py`).
- **Channel guard:** a process-wide wrapper around `Messageable.send` and
  interaction responses refuses to post into the honeypot channel
  (`bot/utils/channel_guard.py`).
- **Moderation shadow mode:** `MOD_DRY_RUN` logs decisions without acting.
- **AI budget:** per-user and monthly limits, enforced with an advisory lock in
  PostgreSQL (`ai_budget_service`); outside an allowlist of channels the bot
  only answers privately (ephemeral, via a button).
- **Outbound HTTP:** remote media is fetched with size caps, no redirects and,
  for user-supplied hosts, DNS pinning to vetted public addresses.
- **Web server:** strict security headers, request size cap, IP banlist with
  optional Cloudflare mirroring, quiet 400s for malformed callbacks.

## Logging

One `logging` call can reach four sinks: stdout, `bot.log`, Discord log
threads (embeds via `EmbedLogger`) and the `bot_logs` table (for admin tooling)
. Routine traffic (health probes, scanner 4xx) is counted, not posted.

## Background tasks and shutdown

Fire-and-forget work goes through `bot.utils.background.spawn`, which keeps a
strong reference and logs failures. Shutdown order and time budgets are
described in [operations.md](operations.md#shutdown).
