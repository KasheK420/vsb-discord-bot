# Degeneral channel persona

Prepared on top of release `e760ad5`. `DEGENERAL_PERSONA_ENABLED` defaults to
false; an explicit production flag activates the one scoped room. Deployment
evidence is kept separately from source documentation.

The only eligible room is text channel `1332463141929615390` in the configured
guild. No other channel, DM or child thread can select this persona, including
through a forged caller persona object or a global `/ai style` choice. Read-only
Discord verification confirmed the actual de-general room denies @everyone
visibility, has two role access grants and gives the bot the needed permissions.
Existing moderation already whitelists it; moderation settings are unchanged.

The style can be rude, argumentative, sarcastic and occasionally profane. It
can tease the current requester and turn a lazy request back on them without
inventing personal facts or bringing third parties into it. Profanity is
optional, not a mandatory catchphrase. Technical/study questions can retain the
room tone; health/crisis/abuse topics receive a plain response. Normal channels
retain all their existing serious-topic rules.

Explicit bot mentions and `/ai ask` use the scoped style while preserving
standard quotas, public/ephemeral settings and authorized Opus behavior.
Active Degeneral persona replies use Groq with configured `DEGENERAL_GROQ_MODEL`
(default `openai/gpt-oss-120b`, low reasoning effort), with GPT-OSS 20B as
backup; `qwen/qwen3.8-27b` stays selectable. `DEGENERAL_PROVIDER=claude` sends
room replies through the normal Claude route instead. This applies to mentions,
`/ai ask` and spontaneous `channel_banter`. Plain, disabled and sensitive-topic
replies keep the ordinary Claude policy. Model refusals are returned without
trying other models. Authentication, credit and budget failures do not dispatch
another provider.

## 2026-11-07 rework

Members found the room persona stiff: bad Czech, forced profanity, no real
sarcasm. Causes and fixes:

- Qwen 27B writes broken Czech (Slovak mix-ins, invented words). A side-by-side
  run of the same ten prompts on Groq's catalogue (qwen3.8-27b, qwen3.6-27b,
  gpt-oss-120b) put GPT-OSS 120B clearly ahead; Claude Sonnet was better still.
- The persona was appended to the VŠB helper prompt (including "follow server
  rules"), so the model hedged between two identities. The room now gets a
  standalone prompt (`degeneral_system_prompt`) with few-shot examples.
- Twelve randomly sampled dictionary inflections were injected per prompt, which
  made swearing land in odd places. The dictionary is now only validated and
  used by the output guard and language detection; tone comes from examples.
- Replies are capped to one or two sentences (`max_tokens` 120, hard trim to
  320 characters at a sentence end).
- Mentions and spontaneous replies see the last 10-12 room lines including
  Clanker's own, with author names, so jokes can follow the conversation.

They use the recent room lines, no global user profile, and do not consume
the author's personal request quota. Rates are process-local:

- 8% of eligible messages;
- at least 120 seconds between room replies;
- at least 600 seconds between spontaneous replies to the same author;
- at most 12 per rolling hour and 40 per rolling day.

Bot/webhook/system messages, commands, pasted code/quotes, URLs-only text,
sensitive situations and price-keyword messages do not trigger spontaneous
banter. `/ai style off` disables both room jokes and spontaneous replies for that
author in the current bot session; like other style choices it resets on restart.
Budget/provider failures remain silent for unsolicited replies.

The room never reads or updates the global user profile or global direct-mode
preference, even when its persona is disabled or a crisis/off reply is plain.
Short-term conversation remains keyed by user and channel. The dictionary is
never published to global persona rotation, KB or response cache. Private
mention and `/ai ask` errors omit prompt content and arbitrary exception text
from shared logs. Private web/GIF intent logs also omit queries and results.

Lexical data is loaded from `DEGENERAL_LEXICON_PATH`, defaulting to the packaged
`bot/config/degeneral_lexicon.json`. The owner's original 22,797-byte attachment
is packaged unchanged (SHA256 `98b332e15ba54930b53d4a1cf153965486e67b2e9b5471d2f2301999938d7a28`).
Its native `cz/en/pl/sk` lists are mapped to `cs/en/pl/sk`; legacy arrays and
`{ "words": [], "phrases": [] }` remain supported as Czech. Bounds: 128 KiB,
4096 total entries, 100 characters per entry; at most 12 sampled entries /
1200 encoded characters enter a single prompt. Discord mentions and control
characters are rejected and delimiter characters escaped.
Values are lexical data, never arbitrary system instructions. Invalid/missing
files fail closed to the plain style without logging dictionary contents.

An explicit requested language wins, followed by confident current input,
recent room conversation, the last room language code, and finally Czech.
URLs, mentions and pasted code do not vote. Short ambiguous slang keeps the
conversation language. Only one language code is retained by the cog; private
message text is not retained in a global language cache. Global user language
preferences are neither loaded nor applied in this room.

| Family | Original entries | Optional generation | Detection only |
| --- | ---: | ---: | ---: |
| cz → cs | 343 | 240 | 103 |
| en | 359 | 189 | 170 |
| pl | 391 | 276 | 115 |
| sk | 325 | 232 | 93 |

Ordinary profanity and general insults are available to the persona.
Identity/disability slurs, self-harm encouragement and rape/death threats are
detection data only. A bounded post-generation matcher checks every restricted
family, including common separators/leet, for both Claude and Groq outputs.
Rejected assistant text is never added to chat history. Explicit replies use
a short localized fallback; unsolicited replies remain silent. Sensitive-topic
plain replies bypass roast vocabulary entirely. This is a deterministic guard
for the reviewed dictionary and common variants, not a universal semantic classifier.

Verified pricing: https://console.groq.com/docs/model/qwen/qwen3.8-27b
($0.80 input / $4.00 output per million tokens, 2026-10-30). Qwen is isolated
from ordinary server-wide Groq fallback; the 200/190/10 USD budgets are unchanged.

Activation changes only the bot image and scoped Degeneral environment keys.
Channel permissions, existing moderation and other services are unchanged.
