# Contract: controlling the bot through the `bot_actions` queue

> **Summary:** how an external admin tool (originally the now-discontinued web
> admin panel, "the web" below) asks the bot to do something by inserting rows
> into `bot_actions`, plus the optional `POST /internal/nudge` wake-up. Written
> 2026-07-28.

A supplement to [`database-contract.md`](database-contract.md). Until now the web could only
**look at** the bot — every moderation action linked to a slash command on
Discord. This document introduces the single path through which the web may
**ask** the bot to do something.

## Why a database queue instead of HTTP calls

The bot has a web server, so the web could call it directly. A queue is better
for three reasons: it survives a bot restart (the action isn't lost, it just
waits), it is an audit log in itself (who, what, when, with what result), and it
doesn't require a shared secret between two containers. The cost is latency —
which the "nudge" below addresses.

## `bot_actions`

```sql
CREATE TABLE IF NOT EXISTS bot_actions (
    id           BIGSERIAL PRIMARY KEY,
    created_at   timestamptz NOT NULL DEFAULT now(),
    requested_by BIGINT NOT NULL,            -- Discord ID of the admin/moderator on the web
    kind         text   NOT NULL,            -- see the catalogue below
    target_id    BIGINT,                     -- user/channel/message, depending on kind
    payload      jsonb  NOT NULL DEFAULT '{}',
    reason       text   NOT NULL,            -- required, also goes into the Discord audit log
    status       text   NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending','done','failed','refused')),
    started_at   timestamptz,
    finished_at  timestamptz,
    error        text,
    result       jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS bot_actions_pending_idx
    ON bot_actions (created_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS bot_actions_target_idx ON bot_actions (target_id, created_at DESC);
```

`refused` ≠ `failed`: *refused* means "the bot declined to do it" (it lacks
permissions, the target has a higher role, the action would break a rule) — it is
a valid answer, not a malfunction. *failed* is an unexpected error. In the UI
they differ in tone: refused in amber with the reason, failed in red.

## Catalogue of kinds

| `kind` | `target_id` | `payload` | what the bot does |
|---|---|---|---|
| `timeout` | user | `{minutes:int}` | times out for N minutes (max 40320 = 28 days) |
| `untimeout` | user | `{}` | removes the timeout |
| `kick` | user | `{}` | kicks from the server |
| `ban` | user | `{delete_days:0..7}` | bans |
| `unban` | user | `{}` | unbans |
| `role_add` | user | `{role_id:"…"}` | adds a role |
| `role_remove` | user | `{role_id:"…"}` | removes a role |
| `message_delete` | message | `{channel_id:"…"}` | deletes the message |
| `warning_reset` | user | `{}` | resets the escalation counter (`user_warning_state`) |
| `honeypot_reset` | user | `{}` | resets the honeypot trap counter |
| `ip_ban` | — | `{ip:"…", hours:int\|null, note:"…"}` | adds an IP rule (including propagation to Cloudflare) |
| `ip_unban` | — | `{ip:"…"}` | removes an IP rule |
| `reload_config` | — | `{}` | reloads `bot_config` immediately instead of waiting for the 60 s cycle |
| `resync_panels` | — | `{}` | re-registers the panels' persistent views |

Unknown `kind` → `refused` with an explanation. The bot **never** crashes on the
content of a row.

## Rules the bot enforces itself (the web must not rely on them)

1. **Role hierarchy.** A target with a role higher than or equal to the bot's →
   `refused` ("Má na Discordu vyšší roli než bot" — "Has a higher role on Discord
   than the bot").
2. **Never against oneself or the bot.** `requested_by == target_id` → `refused`.
3. **Dry-run mode** (`dry_run` in the configuration) → the action is **not
   executed**; `refused` is recorded with a note that dry-run mode is active. A
   silent success would be worse than a refusal.
4. **Payload bounds** are clamped, not rejected: `minutes` 1–40320,
   `delete_days` 0–7, `hours` 1–8760.
5. **A reason is required** and goes into the Discord audit log in the form
   `web: <reason> (<requester name>)`, so it is visible on Discord too that the
   action came from the web and from whom.
6. **Idempotence:** `unban` of an already unbanned user, `untimeout` of a user
   who isn't timed out, `role_remove` of a role the target doesn't have → `done`
   with `result.noop = true`. A repeated attempt must not end in an error.

## Processing

A loop **every 5 s** picks the oldest `pending` rows (batch of max 10, FIFO),
sets `started_at`, executes, and writes `finished_at` + `status` (+ `error` or
`result`). `finished_at` is filled in **on failure too** — no endless retries;
to fix something, insert a new row. Rows are never deleted (audit), cleanup after
180 days.

After startup the bot closes `pending` rows older than 10 minutes as `failed`
("bot byl mimo provoz" — "the bot was offline"), so that day-old bans aren't
executed retroactively.

## Every action is visible on Discord too

A closed row is **always** announced in the admin log channel, through the same
service (`Manual Moderation`) and therefore into the same thread as actions from
slash commands (`bot/cogs/admin.py::_mod_log`). A moderator watching Discord thus
sees web and Discord actions side by side; previously an action from the browser
was visible only in the database.

The embed looks like this:

| field | content |
|---|---|
| title | `🌐 Zásah z webu: <kind> · #<row id>` (for refusals `🌐 Odmítnuto (z webu)`, for failures `🌐 Selhalo (z webu)`) |
| description | `<@requester> (web) → <@target>` (or `(server)` for actions without a target) |
| **Zdroj** (source) | `🌐 web (administrace) · požadavek #<id>` |
| **Akce** (action) | Czech name + `kind` |
| **Moderátor** (moderator) | mention of the requester + their name |
| **Cíl** (target) | `<@id> (id)`; for `message_delete` `zpráva <id>`, never a mention |
| **Důvod** (reason) | `reason` from the row as written by the web (without the `web:` prefix) |
| **Stav** (status) | `✅ provedeno` (done) / `🚫 odmítnuto botem` (refused by bot) / `❌ selhalo` (failed) |
| last field | `Výsledek` (result, from `result`), or `Proč odmítnuto` (why refused), or `Chyba` (error) |

The rules it rests on:

- **`refused` is reported too.** A refusal is an answer, not silence; "the bot
  didn't do it because the target has a higher role" is exactly what the admin
  needs to see. The colour follows the contract: refused in amber (WARNING),
  failed in red (ERROR). An executed punishment stays orange so it isn't
  overlooked in the channel.
- **The request number is in the title**, because the logger deduplicates by
  (service, title) within a 30 s window — two bans in a row would otherwise merge
  into one.
- **It is reported only after the row is closed.** A row that could not be closed
  is executed again, and two embeds about one action would be worse than none.
- **A failure to write to Discord must not change anything.** The action has
  already happened and the row is closed; the logging error is only written to
  the file log.

## The nudge — `POST /internal/nudge`

So that a moderator doesn't wait 5 seconds, the bot exposes on its internal web
server:

```
POST /internal/nudge
Authorization: Bearer <BOT_INTERNAL_TOKEN>
{"co": "actions" | "panels" | "config"}
→ 202 {"ok": true}
```

(`co` is Czech for "what".)

- It listens **only on the Docker network**, never through the proxy (no public
  hostname).
- The token is a shared secret in the environment of both containers
  (`BOT_INTERNAL_TOKEN`). If it is missing in the bot, the endpoint is not
  registered at all.
- The nudge only **wakes up** the loop. It carries no data and must not be the
  only path: if it fails (bot restarting, network), the web ignores it and the
  row is picked up by the regular cycle. The web never waits more than 1 s for
  the nudge response.

## What the web may do

- **INSERT** into `bot_actions` (`requested_by`, `kind`, `target_id`, `payload`,
  `reason`). Nothing more — `status`, the timestamps, `error` and `result` belong
  to the bot.
- **SELECT** to display the status and history of actions.
- Authorisation on the web side: `timeout`/`untimeout`/`warning_reset`/
  `honeypot_reset`/`message_delete`/`ip_ban`/`ip_unban` = **moderator**;
  `kick`/`ban`/`unban`/`role_add`/`role_remove`/`reload_config`/
  `resync_panels` = **admin**. The bot enforces the hierarchy regardless.
