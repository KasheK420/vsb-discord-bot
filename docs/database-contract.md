# Database contract: tables shared with admin tooling

> **Summary:** the tables the bot creates and owns in PostgreSQL (`bot_logs`,
> `moderation_queue`, `bot_config`, `panel_publish_queue`, ...) and exactly who
> may read or write what. The companion web admin panel this contract was
> written for (referred to as "the web" below) is no longer maintained; the
> bot still implements the contract, so any admin tool can use it. Written
> 2026-07-28.

The bot owns the `public` schema and every table below — **they are created by
its migration step at startup** (just like the other tables). The web may write
to them only where this contract explicitly says so. Goal: logs, the moderation
queue, configuration, warning counters, panel publishing and scheduled messages
stop living only in memory or on Discord, so the web can read and operate them.

Contents: §1 `bot_logs`, §2 `moderation_queue`, §3 `bot_config` (+ §3.1 `economy`,
§3.2 `messages`, §3.3 `tickets`), §4 `user_warning_state`,
§5 `panel_publish_queue`, §6 variables in texts, §7 `scheduled_messages`,
§8 rank card, §9 ticket transcripts, §10 re-verification campaign,
§11 `bot_incidents`.

Principles:
- Idempotent DDL (`CREATE TABLE IF NOT EXISTS`, `ALTER … ADD COLUMN IF NOT EXISTS`).
- Discord IDs are always `BIGINT` (never text), timestamps are `timestamptz`.
- No server IP or port in the code — environment variables only.

## 1. `bot_logs` — log stream

```sql
CREATE TABLE IF NOT EXISTS bot_logs (
    id           BIGSERIAL PRIMARY KEY,
    created_at   timestamptz NOT NULL DEFAULT now(),
    level        text NOT NULL CHECK (level IN ('DEBUG','INFO','WARNING','ERROR','CRITICAL')),
    source       text NOT NULL,              -- logger name / cog
    message      text NOT NULL,
    meta         jsonb NOT NULL DEFAULT '{}',
    repeat_count int  NOT NULL DEFAULT 1     -- collapsed repeated lines
);
CREATE INDEX IF NOT EXISTS bot_logs_created_idx ON bot_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS bot_logs_level_idx   ON bot_logs (level, created_at DESC);
```

- **The bot writes** through a `logging.Handler` with asynchronous batching
  (flush every ≤ 2 s or 50 lines; if the DB is down, lines are dropped — logging
  must never take the bot down — and it must NEVER log its own failures to write
  into this table, otherwise it loops).
- Consecutive identical (level, source, message) entries within 60 s →
  `repeat_count + 1` instead of a new row (tracked in the handler's memory, not
  via SELECT).
- Daily cleanup: delete rows older than 30 days (except ERROR/CRITICAL — those
  are kept for 90 days).
- Discord threads (`log_threads`) stay unchanged; the DB is a parallel sink.
- **The web only reads.**

## 2. `moderation_queue` — approval queue

```sql
CREATE TABLE IF NOT EXISTS moderation_queue (
    id             BIGSERIAL PRIMARY KEY,
    created_at     timestamptz NOT NULL DEFAULT now(),
    message_id     BIGINT,
    channel_id     BIGINT NOT NULL,
    user_id        BIGINT NOT NULL,
    content        text NOT NULL,
    reason         text NOT NULL,             -- why the AI/rule flagged it
    severity       text NOT NULL DEFAULT 'medium'
                   CHECK (severity IN ('low','medium','high')),
    ai_meta        jsonb NOT NULL DEFAULT '{}',  -- model, score, category
    status         text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','approved','rejected','expired')),
    decided_by     BIGINT,                    -- Discord ID of the decision maker
    decided_source text CHECK (decided_source IN ('discord','web')),
    decided_at     timestamptz,
    executed_at    timestamptz,               -- when the bot carried out the decision
    error          text                       -- why execution failed
);
CREATE INDEX IF NOT EXISTS mq_status_idx ON moderation_queue (status, created_at);
```

Meanings: `approved` = action approved (delete the message / punish),
`rejected` = false alarm (do nothing, keep the message).

- **Bot:** INSERTs when queueing; at startup it loads `pending` rows (older than
  48 h → `expired`). Every ~15 s it executes rows with `status IN
  ('approved','rejected') AND executed_at IS NULL` and sets `executed_at` (on
  failure it fills `error` and still sets `executed_at` — no endless retries).
  Decisions from Discord buttons are written the same way
  (`decided_source='discord'`, executed immediately).
- **The web may:** UPDATE `pending → approved/rejected` + `decided_by`,
  `decided_source='web'`, `decided_at` (nothing else; `WHERE status='pending'`
  acts as an optimistic lock).

## 3. `bot_config` — configuration readable and editable from the web

```sql
CREATE TABLE IF NOT EXISTS bot_config (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    updated_by text NOT NULL DEFAULT 'bot'   -- 'bot' | Discord ID of the admin on the web
);
```

- **Bot:** at startup it takes the defaults from `moderation.json`, overlays the
  values from `bot_config` on top, and **writes the resulting effective state
  back** under keys prefixed with `effective.`, plus the key `effective._meta` =
  `{"version": …, "loaded_at": …}`. Every 60 s it checks `max(updated_at)` of the
  non-effective keys and reloads on change (no restart).
- **The web may:** upsert keys WITHOUT the `effective.` prefix — and only keys the
  bot knows (whitelist = keys from the defaults). `effective.*` is read-only; this
  way the web always sees what the bot actually uses, even if the overlay failed.

### 3.1 The `economy` section — XP and points collection

The whitelist is not just `moderation.json`: a cog can register its own section
(`BotConfigService.register_defaults`). The economy is the first to do so — the
`economy` key is therefore a full overlay key with deep-merge (send only what you
change; everything else keeps its default).

```jsonc
{
  "enabled": true,                  // master switch for XP collection
  "message": {
    "xp": 5,                        // XP per message
    "points": 1,                    // points per message
    "cooldown_sec": 15              // 0 = no cooldown
  },
  "reaction": {
    "xp": 2,                        // XP per RECEIVED reaction
    "points": 1,
    "cooldown_sec": 60,             // per (reactor, author) pair
    "weight": 1.0,                  // multiplier of the whole reaction reward (0.0–10.0)
    "ignore_bot_reactors": false,   // ignore reactions from bots
    "min_account_age_days": 0       // 0 = off; otherwise ignore younger accounts
  },
  "daily_cap_xp": 500,              // 0 = no cap
  "daily": {                        // `/xp daily` — daily reward in points
    "base": 100,                    // 0–100,000
    "streak_bonus": 25,             // increment per streak day, 0–100,000
    "cooldown_hours": 24            // 1–8760; zero would be an infinite reward
  },
  "diminishing": {                  // diminishing returns
    "enabled": false,
    "window_min": 10,               // window in minutes
    "steps": [                      // the last matching step wins
      {"after": 10, "factor": 0.5},
      {"after": 20, "factor": 0.25}
    ]
  },
  "length_bonus": {                 // bonus for longer messages
    "enabled": false,
    "min_chars": 120,               // measured after cleaning the text
    "bonus_xp": 2,
    "bonus_points": 0
  }
}
```

Rules the web can rely on:

- **Defaults = current behaviour.** Until the web writes anything, the bot
  computes exactly as before (5 XP + 1 point / message, 2 XP + 1 point /
  reaction, cap of 500 XP/day). Environment variables (`XP_PER_MESSAGE` …) form
  the base onto which the overlay is merged.
- The bot reads the section from `effective.economy`, so the web also sees what
  the environment variables enforced.
- Out-of-range values are **clamped, they never crash the bot**: `xp`/`points`
  0–1000, `cooldown_sec` 0–86400, `weight` 0–10, `daily_cap_xp` 0–1,000,000,
  `window_min` 1–1440, max 10 ladder steps, `factor` 0.0–1.0.
- Changes take effect within ~60 s (overlay poll), without a restart.
- The length bonus is measured on the **cleaned** text: links, emoji (unicode
  and custom), mentions and code blocks are removed; three or more identical
  consecutive characters are collapsed to two. So "aaaa…" does not get a bonus.
- `factor` applies only to the base reward; the length bonus is added after it.
  The reward never scales down to zero as long as both the base and the factor
  are positive.
- A reaction to one's own message is always ignored (not configurable).
- The **daily reward** (`daily`) was hard-coded in the cog until 2026-07-28. The
  defaults are still the previous values and the environment variables
  (`DAILY_REWARD_BASE` …) still override them as the base, so existing
  deployments do not change. `cooldown_hours` has a minimum of 1 — zero would
  turn the daily reward into an infinite-points button.

### 3.2 The `messages` section — welcome, goodbye, autoroles, keywords

The second section registered by a cog (`bot/cogs/messages_cog.py` via
`register_defaults`), so deep-merge applies here too: send only what you change.
**All defaults are disabled and all lists are empty** — until the web writes
something, the bot behaves exactly as before.

```jsonc
{
  "welcome": {
    "enabled": false,             // master switch
    "channel_id": 0,              // 0 = not set; nothing is sent without a channel
    "ping_user": true,            // mention the newcomer in `content` (for the notification)
    "replaces_poem": true,        // an enabled custom welcome silences the AI poem
                                  // from welcome_cog; false = BOTH are sent
    "dm": false,                  // also send the same message as a direct message
    "payload": {}                 // shape per §5.1, but WITHOUT `components`
  },
  "goodbye": {
    "enabled": false,
    "channel_id": 0,
    "replaces_poem": true,        // also silences the farewell on leave and on ban
    "payload": {}
  },
  "autorole": {
    "enabled": false,
    "role_ids": [],               // roles for people, max 25 Discord IDs
    "bot_role_ids": [],           // roles for newly joined BOTS, max 25
    "verified_only": false,       // true = roles only once the person gets
                                  //        one of the verification roles
                                  //        (applies to people; a bot never verifies,
                                  //         so it gets them immediately)
    "verified_role_ids": [],      // empty = student/teacher/erasmus/graduate
                                  //         per the bot configuration
    "delay_sec": 0,               // 0–3600; delay against join-and-leave waves
    "skip_bots": true             // true = bots get nothing, not even bot_role_ids
  },
  "keywords": {
    "enabled": false,
    "rules": [                    // max 50 rules
      {
        "id": "menza",            // REQUIRED, ^[a-z0-9][a-z0-9_-]{0,39}$, unique
        "enabled": true,
        "match": "contains",      // contains | word | regex
        "pattern": "kde je menza",// max 500 characters
        "case_sensitive": false,
        "cooldown_sec": 60,       // 0–86400, per (rule, channel)
        "channels": [],           // empty = everywhere
        "ignore_channels": [],
        "reply": {},              // payload per §5.1 without `components` (optional)
        "reaction": "🍽️",         // unicode or "<:name:id>" (optional)
        "delete_message": false,
        "ignore_bots": true
      }
    ]
  }
}
```

Rules the web can rely on:

- **Message payload = §5.1 minus `components`.** A button on a welcome message
  would need a persistent view, and those live in `panel_publish_queue`; a
  payload with `components` is therefore rejected with a Czech error message.
  Role panels are published with the panel editor.
- The payload is validated **only when sending**, not when the configuration is
  loaded: a half-written welcome message saved from the web must not break the
  whole section.
- **One message triggers at most one keyword rule** (the first one that matches,
  in list order). Three rules firing on the same sentence would look like spam.
- A rule that does nothing (no `reply`, `reaction` or `delete_message`) is
  discarded. The same goes for a rule with an invalid regular expression, a
  duplicate `id` or an invalid `reply` — **the remaining rules keep running** and
  the reason is logged.
- `contains` and `word` are escaped, so `c++` is the search text, not a regex.
  `word` uses word boundaries, so "ban" does not match "banán" ("banana").
- Message text is only searched up to 4000 characters (protection against
  regexes with exponential run time on long input).
- Out-of-range values are **clamped, they never crash the bot**: `channel_id`
  and role IDs must be positive numbers (digit strings are accepted too),
  `delay_sec` 0–3600, `cooldown_sec` 0–86400, max 25 roles, max 50 rules, max 50
  channels per list.
- Changes take effect within ~60 s (overlay poll), without a restart. Rules are
  recompiled on reload, not on every message.

### 3.2.1 Automatic roles have a single source of truth

Until 2026-07-28 automatic roles had **two independent sources**: the
`autorole_config` table (managed by the `/autorole` slash command) and this
section (managed from the web). Both paths ran on join and a new member received
the **union** of both lists — so an admin who edited one of them was in fact
changing only half of it, and the other half kept handing out roles.

From now on:

- **The source of truth is `messages.autorole`.** Roles on join are assigned only
  by `bot/cogs/messages_cog.py`; `onboarding_extras_cog` no longer assigns them
  at all.
- **The `/autorole add|remove|list` slash command still works**, but it is a thin
  facade: it reads and writes the same section (overlay key `messages`,
  deep-merge, field `updated_by = discord:<admin id>`). `/autorole list` also
  shows whether the section is enabled and when roles are assigned — a list in a
  disabled section looks like a working setup.
- **`/autorole add` also enables the section** if it was disabled (and allows
  bots when adding a bot role). The old path had no switch at all; writing an ID
  into a disabled section would mean a role that never arrives.
- If the configuration service is not running at the moment, the command **says
  so** and writes nothing — it does not write into a dead table.

**What happens on the first start after deployment.** The bot reads
`autorole_config` once; if it contains anything, it writes the **union** of both
lists (`role_ids`, `bot_role_ids`) into `messages.autorole`, sets
`enabled: true` (and `skip_bots: false` if the table contained bot roles) and
**empties the table**. A union, not a replacement: roles are currently handed out
from both sources, so anything else would silently take away a role someone has
been receiving. `enabled: true` for the same reason — the old path had no switch.

An empty table *is* the "migrated" marker, so the migration cannot run a second
time and resurrect roles the admin has since removed from the configuration. If
writing the configuration fails, the table is not cleared and the migration is
retried on the next start; repeating the union is idempotent.

One consequence worth knowing: if someone had a half-written but **disabled**
role list in the configuration and a non-empty old table at the same time, the
migration merges both and enables them. The result is visible in one place in
the admin panel and can be turned off with one switch — still better than two
lists where nobody knows which one currently applies.

## 4. `user_warning_state` — escalation counters (currently in memory only)

```sql
CREATE TABLE IF NOT EXISTS user_warning_state (
    user_id    BIGINT PRIMARY KEY,
    count      int NOT NULL DEFAULT 0,
    last_at    timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
```

- **Bot:** reads on first use after startup, writes on every change; the
  existing counter decay/expiry rules stay, the state just survives a restart.
- **The web only reads** (user profile in the admin panel).

## 5. `panel_publish_queue` — publishing embeds and role panels from the web

The web has a MEE6-style editor for embeds and role panels. **The web never talks
to Discord** — it writes a row into the queue and the bot executes it within
~10 s.

```sql
CREATE TABLE IF NOT EXISTS panel_publish_queue (
    id                BIGSERIAL PRIMARY KEY,
    created_at        timestamptz NOT NULL DEFAULT now(),
    requested_by      BIGINT,                    -- Discord ID of the admin on the web
    channel_id        BIGINT NOT NULL,
    message_id        BIGINT,                    -- NULL = new message, otherwise edit the live one
    payload           jsonb NOT NULL DEFAULT '{}',
    action            text NOT NULL DEFAULT 'publish'
                      CHECK (action IN ('publish','update','unpublish')),
    status            text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','done','failed')),
    processed_at      timestamptz,
    error             text,                      -- human-readable failure reason
    result_message_id BIGINT                     -- ID of the message the bot sent/edited
);
CREATE INDEX IF NOT EXISTS ppq_status_idx ON panel_publish_queue (status, created_at);
CREATE INDEX IF NOT EXISTS ppq_live_idx   ON panel_publish_queue (result_message_id, id DESC)
    WHERE status = 'done' AND result_message_id IS NOT NULL;
```

Meaning of the actions:

| `action` | `message_id` | what the bot does |
|----------|--------------|-------------------|
| `publish` | NULL | sends a new message, returns `result_message_id` |
| `publish` | set | edits that message (idempotent re-publish) |
| `update` | **required** | edits the live message; without `message_id` → `failed` |
| `unpublish` | **required** | deletes the message; already deleted = success |

- **Bot:** every ~10 s it loads `pending` rows (FIFO by `id`, batch of 10),
  validates the payload, executes it and writes `status` + `processed_at` +
  `result_message_id` or `error`. `processed_at` is filled in on failure too —
  **no row is retried forever**. To fix something, the web inserts a NEW row.
- Rows are never deleted; the table doubles as an audit log of what was
  published.
- At startup the bot loads the newest `done` row for each `result_message_id`
  (except `unpublish`) and **re-registers the persistent view** from its payload
  — buttons keep working after a restart.
- **The web may:** INSERT (`channel_id`, `message_id`, `payload`, `action`,
  `requested_by`). The columns `status`, `processed_at`, `error` and
  `result_message_id` belong exclusively to the bot.

### 5.1 The `payload` schema (the editor is built against this)

```jsonc
{
  "panel_id": "hry-2026",       // REQUIRED. ^[a-z0-9][a-z0-9_-]{0,39}$
                                // Stable panel ID — it is part of the buttons'
                                // custom_id. Changing it = old components stop
                                // working. Never edit it on a live panel.

  "content": "plain text",      // optional, max 2000 characters

  "embed": {                    // optional, but there must be either embed or content
    "title": "Title",                        // max 256
    "description": "Description with **markdown**", // max 4096
    "url": "https://…",                      // http/https only
    "color": 5793266,                        // int 0–16777215 OR "#5865F2"
    "timestamp": "2026-07-28T10:00:00Z",     // ISO 8601
    "author":    {"name": "…",               // max 256
                  "url": "https://…",
                  "icon_url": "https://…"},
    "footer":    {"text": "…",               // max 2048
                  "icon_url": "https://…"},
    "image":     "https://…",                // or {"url": "https://…"}
    "thumbnail": "https://…",                // or {"url": "https://…"}
    "fields": [                              // max 25 fields
      {"name": "Field title",                // max 256, required
       "value": "Field text",                // max 1024, required
       "inline": false}
    ]
  },

  "components": [               // optional, max 5 rows
    {                           // BUTTON ROW: 1–5 buttons
      "type": "buttons",
      "buttons": [
        {                       // role button (toggle)
          "key": "unlock",                   // REQUIRED, ^[a-z0-9][a-z0-9_-]{0,39}$
                                             // unique within the panel
          "action": "toggle_role",           // currently the only button action
          "role_id": 895558055767457822,     // int or digit string
          "label": "Odemknout 18+",          // max 80; label OR emoji required
          "emoji": "🔞",                      // unicode or "<:name:id>"
          "style": "success"                 // primary|secondary|success|danger
        },
        {                       // link button — no key, no interaction
          "label": "Mapa VŠB",
          "emoji": "🗺️",
          "url": "https://mapy.vsb.cz/maps/"
        }
      ]
    },
    {                           // SELECT ROW: exactly one select per row
      "type": "select",
      "key": "fakulta",                      // REQUIRED, unique within the panel
      "action": "set_roles",                 // currently the only select action
      "placeholder": "Vyber fakultu…",       // max 150
      "min_values": 0,                       // 0–number of options
      "max_values": 1,                       // 1–number of options, ≥ min_values
      "options": [                           // 1–25 options
        {"label": "EKF",                     // max 100, required
         "role_id": 787052684821528636,      // required, unique within the select
         "emoji": "<:ekf:888178929691660298>",
         "description": "Ekonomická fakulta",// max 100
         "default": false}
      ]
    }
  ]
}
```

Validated limits (rejection = `status='failed'`, `error` = list of problems in
Czech, no crash and no Discord call):

- embed: title 256, description 4096, 25 fields, field name 256, field value
  1024, footer 2048, author 256, **total of all texts 6000**;
- URLs may only be `http://` or `https://` (protects against `javascript:`);
- components: max **5 rows**, a row = **max 5 buttons OR 1 select**, a select
  has 1–25 options, `min_values ≤ max_values ≤ number of options`;
- `key` must be unique across the whole panel, a `role_id` must not repeat within
  one select;
- `custom_id` is built as `vsb:web:<panel_id>:<key>` and must fit into 100
  characters (hence the 40 + 40 limit).

### 5.2 How persistent views work

Interactive components use a `custom_id` of the form
**`vsb:web:<panel_id>:<key>`** — four segments, no `message_id`. Consequences:

- the view survives a bot restart (the bot re-registers it at startup from the
  payload of the latest `done` row), and survives edits and re-publishing of the
  message;
- four segments cannot collide with the hand-written panels in `vsb_panels_cog`
  (`vsb:<panel>:<row>`, three segments) nor with their buttons (`vsbb:…`);
- role assignment goes through the **same** `_apply_role_diff` as the faculty
  panels, including the "role is above the bot" check and the ephemeral
  confirmation to the user;
- a `toggle_role` button toggles the role (has it → remove, doesn't → add); a
  `set_roles` select sets exactly the selected subset of its options
  (deselecting = removing the role).

Link buttons have no `custom_id`, so the view stays persistent even with them.

## 6. Variables in texts (`{user}`, `{server}`, …)

Before this version the bot **did not substitute** variables — the literal text
`{user}` was sent to Discord. From now on a single place substitutes them
(`bot/utils/variables.py`), and this applies to panels, welcome and goodbye
messages, keyword replies and scheduled messages.

| token | substituted with | where it has a value |
|-------|------------------|----------------------|
| `{user}` | mention of the person (`<@id>`) | welcome, goodbye, keyword reply |
| `{server}` | server name | everywhere |
| `{počet_členů}` (member count) | server member count, with thousands separators | everywhere |
| `{role}` | the role relevant in that place | panel button and option labels; welcome, goodbye and keyword reply (see below) |

Three rules the web preview is built on:

1. **An unknown variable stays literal.** `{something_unknown}` passes through
   unchanged and without an exception. The same applies to a variable that has
   no value in the given context: a panel is a broadcast message with no
   recipient, so `{user}` in a panel visibly stays unsubstituted — and it is
   immediately clear it doesn't belong there.
2. **`{{` and `}}` are literal `{` and `}`.** Without this it would be impossible
   to write a JSON example or explain how variables are written.
3. **Substitution happens AFTER validation** and the result is truncated to
   Discord's limits. If substitution happened earlier, the title limit would be
   computed from the eight characters of "{server}" instead of the server name,
   and the message would only be rejected by Discord.

Details: variable names are compared ignoring case, spaces inside the braces and
diacritics, so `{počet_členů}`, `{Počet_Členů}` and `{pocet_clenu}` are the same.
Substitution applies to `content`, to all embed **texts** (title, description,
author name, footer, field names and values) and to component labels; **URLs are
not substituted** — a variable inside a URL would make it invalid and Discord
would reject the whole embed.

### `{role}` — what it means and where it comes from

`{role}` means **"the role relevant in this place"** and has exactly two sources:

1. **On a panel component**, the role that button or option **grants**
   (`components[].buttons[].role_id`, `options[].role_id`). It is substituted
   into the `label` and, for an option, also into `description`, so "Chci
   {role}" ("I want {role}") on two buttons yields two different buttons. This is
   unambiguous: a component has exactly one role.
2. **In a message addressed to a specific person** (welcome, goodbye, keyword
   reply), their **highest real role** — i.e. the highest-positioned one other
   than `@everyone`. "Ověřený student" ("Verified student"), not "@everyone".

The **role name is substituted as plain text**, not as a `<@&id>` mention. The
reason is practical: the same value also goes into button labels, where Discord
does not render mentions, and two different forms of the same variable would be
worse than consistent text. (That is why the sample value in the preview is
`Ověřený student`, not `@Ověřený student`.)

Where neither source applies, **the token stays literal** — per rule 1 above.
Specifically:

- in the **shared panel text** (`content`, embed): a panel grants several roles
  and picking one of them would be a lie;
- in a **scheduled message**: it has neither a recipient nor components;
- for a **newcomer who so far only has `@everyone`**;
- for a **role the guild does not know** (deleted between saving and publishing
  the panel).

An empty string is never substituted: "Vítej mezi " ("Welcome among ") without
the end of the sentence is worse than a visible "Vítej mezi {role}", because at
first glance it does not look like an error.

## 7. `scheduled_messages` — scheduled and recurring messages

```sql
CREATE TABLE IF NOT EXISTS scheduled_messages (
    id            BIGSERIAL PRIMARY KEY,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    name          text NOT NULL,             -- human-readable name for the web list
    channel_id    BIGINT NOT NULL,
    payload       jsonb NOT NULL DEFAULT '{}',   -- §5.1 without `components`
    schedule_kind text NOT NULL DEFAULT 'once'
                  CHECK (schedule_kind IN ('once','cron','interval')),
    run_at        timestamptz,               -- only for 'once'
    cron_expr     text,                      -- only for 'cron'
    interval_min  int,                       -- only for 'interval'
    enabled       boolean NOT NULL DEFAULT false,
    last_run_at   timestamptz,
    next_run_at   timestamptz,               -- NULL = "recompute"
    last_error    text,                      -- in Czech, shown next to the row
    run_count     int NOT NULL DEFAULT 0,
    created_by    BIGINT                     -- Discord ID of the admin on the web
);
CREATE INDEX IF NOT EXISTS sched_msg_due_idx
    ON scheduled_messages (next_run_at) WHERE enabled;
CREATE INDEX IF NOT EXISTS sched_msg_updated_idx
    ON scheduled_messages (updated_at DESC);
```

Ownership split:

- **The web may** INSERT / UPDATE / DELETE `name`, `channel_id`, `payload`,
  `schedule_kind`, `run_at`, `cron_expr`, `interval_min`, `enabled`,
  `created_by`, `updated_at`.
- **The bot owns** `next_run_at`, `last_run_at`, `run_count`, `last_error`, and is
  the only one allowed to set `enabled = false` (after sending a one-off message
  or for an unworkable schedule).
- **Whenever the web changes anything about the schedule, it sets
  `next_run_at = NULL`.** That is the only "recompute" signal that exists between
  the web and the bot; the bot computes it on its next pass. Without it, an edited
  cron would have no effect until the next run.

Bot loop (~30 s):

1. Loads enabled rows that are due (`next_run_at <= now()`) or not yet computed
   (`next_run_at IS NULL`).
2. A row with `next_run_at IS NULL` is **only scheduled, not sent in the same
   pass** — saving a schedule on the web must not also send it. (Exception: a
   one-off message whose time has already passed and is within tolerance is sent
   immediately.)
3. A due row is sent, and `last_run_at`, `run_count` and a new `next_run_at` are
   filled in. `once` is disabled after sending.

Failure policy (no row is retried forever):

| situation | what the bot does |
|-----------|-------------------|
| invalid payload | `last_error` + `enabled = false` (it won't fix itself) |
| invalid cron / impossible date (31 February) | `last_error` + `enabled = false` |
| one-off message missed its time by more than 24 h | `last_error` + `enabled = false` |
| channel doesn't exist or the bot can't see it | `last_error`, `next_run_at` set to the next occurrence, schedule keeps running |
| Discord refused (outage, permissions) | same — retried at the next occurrence |

### 7.1 Cron: what the parser supports

Five space-separated fields: `minute hour day month day_of_week`.

| syntax | meaning |
|--------|---------|
| `*` | anything |
| `5` | a specific value |
| `1,5,9` | a list |
| `1-5` | a range |
| `*/15` | a step over the whole range |
| `0-30/10` | a step within a range |

Ranges: minute 0–59, hour 0–23, day 1–31, month 1–12, day of week 0–6 (Sunday
is 0, `7` is accepted as a synonym).

It does **not** support names (`MON`, `JAN`), `@daily`, `L`, `W`, `#`, seconds or
years. An invalid expression returns a Czech sentence naming the field ("Pole
„hodina“: hodnoty musí být mezi 0 a 23." — "Field 'hour': values must be between
0 and 23.") — the web shows it next to the field, and the bot uses it to disable
the schedule.

Two semantics that matter:

- **Time is local (Europe/Prague).** "Every day at 9:00" means nine in the
  morning in Ostrava. The database stores `timestamptz`, i.e. the correct
  instant.
- **Day of month and day of week are UNIONED** when both are restricted —
  `0 0 13 * 5` means "the 13th and also every Friday", not "Friday the 13th".
  It is surprising, but that is how cron behaves everywhere else.

Interval: minimum 5 minutes, maximum 31 days. Missed times are **skipped** —
after a four-hour outage one more message arrives, not twenty-four.

## 8. Rank card

The bot **already supports** the rank card and nothing about it changes:
`/level rank`, `/level me` and the prefix commands `!rank` / `!levels` render a
PNG (avatar in a circle, name, level, position, progress bar) in
`bot/cogs/leveling_cog.py` using Pillow, which is in `requirements.txt` and in
the production image (`python:3.11-slim` + `fonts-dejavu-core`). If Pillow or the
rendering fails, the cog sends a text variant with a unicode bar —
`render_bar()` in `leveling_queries.py`. The web therefore neither configures nor
displays anything about the rank card; it is a Discord feature, not an admin one.

## 9. `support_ticket_messages` — ticket transcripts (since 29 July 2026)

```sql
support_tickets(id, guild_id, channel_id, thread_id, opener_id, subject,
                state, claimed_by, created_at, closed_at, closed_by)

support_ticket_messages(id, ticket_id, author_id, kind, content, at)
```

Until 29 July 2026 the second table, despite its name, was only an audit: four
rows per ticket (`open`, `claim`, `close`, `reopen`) and nothing more. The ticket
cog now has an `on_message` listener, so what the member and the team actually
wrote is stored too, and the web can display the whole ticket.

### 9.1 What is stored and what is not

| Stored | Not stored |
|---|---|
| message text | file contents (attachments are not downloaded) |
| author ID (`author_id`) | message edits |
| time (`at`) | reactions |
| for attachments, **name and link** | message deletions |

Attachments go into the **same row** as the message text, formatted as
`[příloha] name — link` below the text. There is deliberately no separate
`kind='attachment'`: an attachment without the sentence that goes with it makes
no sense, and two rows with the same author and time would have to be glued back
into one bubble by the web.

**Attachment links are signed and expire.** Since 2024 Discord adds
`?ex=&is=&hm=` to CDN URLs and rejects them after roughly 24 hours. The full URL
is stored because it doesn't work at all without the signature — but the web must
say that an older link may not open anything, otherwise it looks like the web's
fault.

Truncation: 2000 characters, the same cap that `add_message` has used for `open`
from the start. Truncation is now visible — the content ends with `… [zkráceno]`
("[truncated]"). Text is truncated first, not the attachment list.

### 9.2 Record kinds (`kind`)

| `kind` | Written by | `content` |
|---|---|---|
| `open` | opener | `[category] subject` + description from the form |
| `message` | opener or team | message text + attachment lines |
| `claim` / `close` / `reopen` | team | a fixed English marker, not readable text |
| `notice` | bot | wording of the archiving notice (see §9.3) |
| `purged` | bot (`author_id = 0`) | tombstone after retention (see §9.4) |

The web must render `message` and `open` as text bubbles and the rest as system
events. `author_id = 0` means the bot, not a user with ID zero.

### 9.3 Members know about archiving in advance

Storing people's private conversation with a moderator without telling them is
out of bounds, even if it is "just" support. The sentence is therefore in three
places:

1. **in the panel** where the ticket is opened — a bullet in "Dobré vědět"
   ("Good to know"), i.e. before anyone clicks;
2. **in the ticket's opening embed** — the field "🔒 Než začneš psát" ("Before you
   start writing") in the first post of the thread, including the retention
   period;
3. **as a one-time message in already open threads** that were created before
   archiving was enabled.

Point 3 is idempotent via the database, not an in-memory flag: after sending, a
`kind='notice'` row is created and the selection of threads to notify checks
`NOT EXISTS (… kind='notice')`. A bot restart therefore won't send the notice
twice. The order "send first, then record" is deliberate — if the write fails,
the notice is repeated, which is a better failure than a notice that never
arrives.

### 9.4 Retention: 90 days after closing

Ticket conversations are personal data — a student describes their problem,
sometimes even with a screenshot of their own timetable. The daily cleanup
(`purge_loop`, 24 h) therefore deletes the transcript **content** of tickets
closed more than `retention_days` ago. Ticket metadata (who, when, subject,
state, who closed it) remains — statistics and history are not lost.

**Why 90 days:** in practice a closed ticket gets reopened within a few weeks
(ban appeal, "the same thing is happening to me again"), and practically never
after a quarter. At the same time it is short enough that a year-old private
conversation that serves no purpose doesn't sit on the server.

After the cleanup, **one `kind='purged'` row** remains for the ticket. Without it
a deleted transcript would look exactly like a ticket from before archiving
existed — and the web would have to describe both situations with a single, and
therefore necessarily inaccurate, sentence. Running it repeatedly is safe:
`purged` rows are never deleted and never created twice.

### 9.5 The `tickets` section in `bot_config` (§3)

```json
{
  "archive_messages": true,
  "retention_days": 90,
  "purge_enabled": true
}
```

- `archive_messages` — switch for the whole archiving feature. When `false`,
  `on_message` writes nothing; the notice in the thread remains, which harms no
  one.
- `retention_days` — 1 to 3650; out-of-range values are clamped, nonsense falls
  back to 90. The value is included in the notice text, so the thread doesn't say
  something different from what the bot does.
- `purge_enabled` — the cleanup can be disabled separately (for debugging)
  without stopping archiving.

The section is registered by the ticket cog via `register_defaults("tickets", …)`,
so it is a full overlay key with deep-merge and is mirrored into
`effective.tickets`.

### 9.6 Performance: `on_message` runs on every message

On a server with three and a half thousand members, "is this a ticket?" is a
question asked hundreds of thousands of times a day. It must not be a SELECT. The
cog therefore keeps an in-memory map `thread_id -> ticket_id` of all
**non-closed** tickets:

- it is filled on `cog_load` (and again on `on_ready`, in case the database pool
  wasn't running yet at startup),
- entries are added when a ticket is created (**before** the first `send`, so a
  message written right after the thread opens isn't lost) and when it is
  reopened,
- entries are removed when a ticket is closed and when the thread is deleted.

The listener therefore performs no SELECT at all; the only I/O is an INSERT, and
only once it is certain the message is in a ticket and there is something to
store. Closed tickets are intentionally not in the map — the thread is archived
and locked, nobody writes into it. A write failure is only logged (`debug`) and
never bubbles up: the other cogs' `on_message` handlers run independently, but an
exception from here would show up in the log for every line anyone writes in a
ticket.

Tickets are recognised **exclusively by `thread_id`**, never by thread name —
anyone with permission to manage threads may rename one.

### 9.7 What the web must handle

- A ticket **created before** archiving was deployed has no `message` rows and
  never will. They cannot be reconstructed retroactively. The web must say so in
  a sentence ("archiving has been running since …"), not with an empty window.
- A ticket with a `purged` row must say that the transcript was deleted by
  retention.
- Message content is user-supplied text. React escapes it by itself; inserting raw
  HTML (`dangerously…InnerHTML`) must never be used for it, nor for attachment
  links.

## 10. Re-verification campaign (since 2 August 2026)

A yearly campaign that removes verification and asks people to verify again.
Until August 2026 its entire state lived in JSON files inside a container that
did not have `/app/data` mounted — the first image update would have
silently discarded the role backups of 2,939 people. That is why the state is in
the database, and why the web can see it too.

**The web only READS these tables.** The campaign may be controlled only by staff
via Discord (`/auth campaign`), because it is the only bot operation that touches
thousands of people at once, and having two control points for it is a way to
start it by mistake.

### `reverification_backups` — what was removed from whom

| column | type | meaning |
|---|---|---|
| `discord_id` | BIGINT PK | user |
| `role_ids` | BIGINT[] | removed roles |
| `campaign` | TEXT | campaign label, `YYYY-MM` |
| `removed_at` | timestamptz | when the roles were removed |
| `restored_at` | timestamptz | NULL = still waiting to be restored |
| `restored_via` | TEXT | `sso` \| `claim` \| `staff` |

Rows with `restored_at IS NULL` are people who still don't have their roles back.
For the web this is the most useful number of the whole campaign.

### `reverification_state` — run state (single row, `id = 1`)

`campaign`, `in_progress`, `queue` (BIGINT[] of those remaining), `total`,
`processed`, `started_at`, `finished_at`, and since 2 August the wave columns:
`wave_index`, `wave_remaining`, `wave_started_at`, `paused`.

The campaign runs in waves: the first is a pilot (50 people), after which
`paused` automatically switches to `true` — it waits for human confirmation. The
web should display this state prominently, because "paused" means a human is
being waited on.

### `reverification_notices` — who received the notice

PK `(discord_id, campaign)`, columns `method` (`dm` \| `unreachable`), `error`,
`attempts`, `notified_at`. `method <> 'dm'` are people who could not be reached —
in August 2026 that was 1,123 out of 3,298.

### `reverification_optouts` — who chose Guest/Graduate instead of verifying

PK `(discord_id, campaign)`, column `role` (`host` \| `absolvent`).

## 11. `bot_incidents` — recurring errors

`EmbedLogger.log_error` marks every error as CRITICAL, so alerting on individual
errors makes no sense. An incident is created only when the same fingerprint
**repeats** (default threshold 5× within 10 minutes, then an hour of silence).

| column | type | meaning |
|---|---|---|
| `fingerprint` | TEXT PK | md5 of (service, exception type, normalised message), 12 characters |
| `service`, `error_type`, `message`, `context` | TEXT | what happened |
| `occurrences` | INTEGER | total count |
| `alerts` | INTEGER | how many times an alert was sent |
| `status` | TEXT | `open` \| `ack` \| `closed` |
| `first_seen`, `last_seen` | timestamptz | |

The fingerprint is md5, **not** `hash()` — the built-in hash is randomised per
process (PYTHONHASHSEED), so the same error would get a different ID after every
restart. The same `fingerprint` also appears as the "Error ID" in the Discord
embed, so a specific incident can be looked up by it.

The web may **write** `status` (handling an incident from the admin panel) — the
only field in this table it may write. Everything else is owned by the bot. When
a closed incident reappears, the bot sets it back to `open` by itself.

## Deployment order

1. The bot with the migration + writes (the tables are created when the bot
   starts).
2. The web reads/writes according to the contract — pages must also handle the
   state "table doesn't exist yet" (the bot hasn't migrated yet):
   `undefined_table` → an honest message, not a crash.
