<div align="center">

# Clanker

**Moderation, university SSO verification and an AI assistant for the
[VŠB-TUO](https://www.vsb.cz) student Discord server.**

![Python 3.11](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)
![discord.py](https://img.shields.io/badge/discord.py-2.7-5865F2?logo=discord&logoColor=white)
![PostgreSQL 15](https://img.shields.io/badge/PostgreSQL-15-336791?logo=postgresql&logoColor=white)
[![License: GPL v3](https://img.shields.io/badge/license-GPLv3-blue)](LICENSE)

</div>

Clanker runs the Discord server of VŠB – Technical University of Ostrava
students: thousands of members, verified against the university's CAS single
sign-on, moderated by a mix of rules, heuristics and an LLM, and helped by an
AI assistant that knows the server and the school. User-facing text is Czech;
the code and docs are English.

## Features

**Verification**
- One-click verification through VŠB CAS; students and teachers get their
  roles automatically, with hashed audit records and replay protection.
- A yearly re-verification campaign, and self-service role repair when the
  database and Discord disagree.

**Moderation**
- Spam, raid, cross-channel and invite detection, escalating
  warnings → timeouts → kicks, with a shadow mode for tuning.
- A honeypot channel that catches self-bots, and an IP banlist for the web
  server with optional Cloudflare mirroring.
- AI-assisted review queue (`moderation_queue`) that external admin tools can
  work through, plus a Hall of Shame that reports moderation actions.

**AI assistant**
- `/ai ask`, mention replies and message context menus, grounded in a
  Markdown knowledge base. Groq and Anthropic models with per-user and
  monthly budgets.
- Private (ephemeral) answers outside designated channels; mention and
  prompt-injection guards on every reply.

**Community**
- XP and levels with rendered rank cards, Hall of Fame cards, welcome cards,
  reaction / self roles, temporary voice channels, tickets with transcripts,
  events, polls, reminders, giveaways, a kupi.cz price watch and a daily
  curated media feed.

**Operations**
- Graceful shutdown within Docker's 10 s budget, health endpoint and
  container healthcheck, structured logging to Discord threads and
  PostgreSQL, hash-pinned dependencies and a non-root image.

## Architecture at a glance

```
Discord gateway ──► VSBBot (bot/main.py) ──► cogs (slash commands, listeners)
                          │                         │
                          ├─► services (auth, AI, moderation, logging, health)
                          ├─► aiohttp web server (CAS callback, /health, /internal/nudge)
                          └─► asyncpg pool ──► PostgreSQL (each module owns its tables)
```

Cogs stay thin; decisions live in pure functions under `bot/utils/*_logic.py`
so they are unit-tested without Discord. Details in
[docs/architecture.md](docs/architecture.md).

## Quick start

Requirements: Docker with Compose, a Discord bot token (with the Message
Content and Server Members intents enabled) and, for verification, a CAS
service URL registered with your university's SSO.

```sh
git clone https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT.git
cd py_VSB_Discord_Moderation_BOT
cp .env.example .env          # set DISCORD_BOT_TOKEN, DISCORD_GUILD_ID, CAS_STATE_SECRET, DB_PASSWORD
docker compose up -d --build  # PostgreSQL + bot
make smoke                    # waits for login, checks logs and /health
```

The bot creates its own tables on first start. Role and channel IDs default
to the VŠB server; override them in `.env` for your own server. CAS
verification needs a service URL registered with your university's SSO; the
rest of the bot works without it. Moderation starts in shadow mode
(`MOD_DRY_RUN=true`): it only logs what it would do until you turn that off.

## Configuration

All settings are environment variables; [`.env.example`](.env.example) lists
every one with its default, and [`bot/utils/config.py`](bot/utils/config.py)
is the source of truth.

| Variable | Purpose |
| --- | --- |
| `DISCORD_BOT_TOKEN`, `DISCORD_GUILD_ID` | Bot token and the one guild it serves (required) |
| `CAS_STATE_SECRET`, `CAS_SERVICE_URL` | Signs pending SSO logins; callback URL registered with the CAS server |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | PostgreSQL connection (compose sets host and port itself) |
| `*_ROLE_ID`, `*_CHANNEL_ID` | Discord roles and channels; `0` turns a feature off |
| `GROQ_API_KEY`, `ANTHROPIC_API_KEY`, `*_BUDGET_USD` | AI providers and monthly spending limits |
| `MOD_DRY_RUN` | Shadow mode for moderation (default `true`) |
| `HALL_OF_FAME_ENABLED`, `DEGENERAL_PERSONA_ENABLED`, `XP_ENABLED` | Feature switches |
| `BOT_INTERNAL_TOKEN` | Enables `POST /internal/nudge` for external admin tools |
| `CF_API_TOKEN`, `CF_ZONE_ID` | Optional Cloudflare mirror of the IP banlist |

## Development

This repository has no hosted CI; run the checks locally before you push.

```sh
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
make install      # locked runtime deps + pinned dev tools
make check        # ruff, black --check, isort --check, mypy, unit tests
pre-commit install   # optional: run black, isort and ruff on every commit
```

| Suite | Command | What it covers |
| --- | --- | --- |
| Unit | `make test` | ~3,900 tests: logic, cogs with fakes, AI pipeline, webserver |
| End-to-end (HTTP) | `pytest tests/test_e2e_webserver.py` | the real aiohttp server: health, CAS callback, error pages |
| Smoke | `pytest tests/test_smoke_imports.py` | every module imports, every cog is a `Cog` |
| Integration | `make test-integration` | ~220 tests against PostgreSQL (`TEST_DATABASE_URL`), incl. a fresh-install verification run |
| Deployment | `make smoke` | a running container: login, command sync, no traceback, `/health` |

See [CONTRIBUTING.md](CONTRIBUTING.md) for conventions.

## Documentation

- [Architecture](docs/architecture.md): layers, startup, verification flow, safety rails
- [Operations](docs/operations.md): configuration, deploys, shutdown, backups, dependencies
- [Database contract](docs/database-contract.md) and [bot actions queue](docs/bot-actions-contract.md): tables shared with external admin tooling
- Feature notes: [price watch AI](docs/clanker-price-ai.md), [Daily18 feed](docs/daily18.md), [de-general persona](docs/degeneral-persona.md)
- [Knowledge base](kb/README.md) used by the AI assistant

## Security

Please report vulnerabilities privately, see [SECURITY.md](SECURITY.md).

## License

Licensed under [GPL-3.0-or-later](LICENSE). Made by [KasheK420](https://github.com/KasheK420)
and contributors for the VŠB student community.
