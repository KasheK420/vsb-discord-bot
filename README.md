<div align="center">

# Clanker

**Moderation, university SSO verification and an AI assistant for the
[VŠB-TUO](https://www.vsb.cz) student Discord server.**

[![Tests](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/05-tests-uv.yml/badge.svg)](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/05-tests-uv.yml)
[![Integration](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/06-integration-postgres.yml/badge.svg)](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/06-integration-postgres.yml)
[![Ruff](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/01-ruff-lint.yml/badge.svg)](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/01-ruff-lint.yml)
[![Mypy](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/03-mypy.yml/badge.svg)](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/03-mypy.yml)
[![Docker](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/04-docker-build.yml/badge.svg)](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/actions/workflows/04-docker-build.yml)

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
- AI-assisted review queue shared with a web admin panel, plus a Hall of
  Shame that reports moderation actions.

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

## Quick start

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
rest of the bot works without it.

## Development

```sh
make install   # locked runtime deps + pinned dev tools
make check     # ruff, black, isort, mypy, unit tests (same as CI)
```

| Suite | Command | What it covers |
| --- | --- | --- |
| Unit | `make test` | ~3,900 tests: logic, cogs with fakes, AI pipeline, webserver |
| End-to-end (HTTP) | `pytest tests/test_e2e_webserver.py` | the real aiohttp server: health, CAS callback, error pages |
| Smoke | `pytest tests/test_smoke_imports.py` | every module imports, every cog is a `Cog` |
| Integration | `make test-integration` | ~220 tests against PostgreSQL, incl. a fresh-install verification run |
| Deployment | `make smoke` | a running container: login, command sync, no traceback, `/health` |

See [CONTRIBUTING.md](CONTRIBUTING.md) for conventions.

## Documentation

- [Architecture](docs/architecture.md): layers, startup, verification flow, safety rails
- [Operations](docs/operations.md): configuration, deploys, shutdown, backups, dependencies
- [Web panel DB contract](docs/2026-07-28-db-kontrakt-web.md) and [control queues](docs/2026-07-28-kontrakt-ovladani.md)
- Feature notes: [price watch AI](docs/clanker-price-ai.md), [Daily18 feed](docs/daily18.md), [de-general persona](docs/degeneral-persona.md)
- [Knowledge base](kb/README.md) used by the AI assistant

## Security

Please report vulnerabilities privately, see [SECURITY.md](SECURITY.md).

## License

[GPL-3.0-or-later](LICENSE). Made by [KasheK420](https://github.com/KasheK420)
and contributors for the VŠB student community.
