# Contributing

Thanks for helping. This bot runs on a real student server, so changes are
reviewed with production in mind: small, tested, and reversible.

## Setup

```sh
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
make install                                    # locked runtime deps + dev tools
pre-commit install                              # optional: black, isort, ruff on commit
make test
```

Run the bot locally with `docker compose up -d --build` after filling in
`.env` (see [docs/operations.md](docs/operations.md)). Use a test Discord
server, never the production one.

Integration tests need PostgreSQL:

```sh
docker run -d --name pg-test -p 5433:5432 -e POSTGRES_USER=itest \
  -e POSTGRES_PASSWORD=itest -e POSTGRES_DB=vsb_bot_test postgres:15-alpine
TEST_DATABASE_URL=postgresql://itest:itest@127.0.0.1:5433/vsb_bot_test make test-integration
```

The test fixtures refuse to run against databases named like production ones.

## Before opening a pull request

There is no hosted CI, so run the checks locally: `make check` (ruff, black,
isort, mypy, unit tests) and, if you touched SQL or schemas,
`make test-integration`. If you changed `requirements.txt`, run `make lock`;
if you changed the Dockerfile, run `docker compose build`.

## Conventions

- **Language:** code, identifiers, comments, docstrings and docs are in
  English. Text shown to users on Discord is Czech.
- **Comments** explain *why* (a constraint, an incident, a Discord quirk), not
  what the next line does. Keep them short; put longer reasoning in the
  docstring of the function it belongs to.
- **Formatting:** black + isort (line length 100), ruff for lint. Do not
  silence a rule with `# noqa` without a reason next to it.
- **Types:** new modules must pass mypy. Modules in the typing-debt list in
  `pyproject.toml` may only leave it, never join it.
- **Logic:** put decisions in pure functions (`bot/utils/*_logic.py`) and test
  them directly; keep cogs thin.
- **Database:** add tables and columns in the module's `ensure_schema()` with
  `IF NOT EXISTS`; it runs on every start and must be idempotent.
- **Async:** no bare `asyncio.create_task()` (use `bot.utils.background.spawn`),
  no blocking calls on the event loop (use `asyncio.to_thread`), and prefer
  `asyncio.timeout()` over `wait_for()`.
- **Messages:** always pass safe `allowed_mentions`; never echo user or AI text
  that could ping `@everyone`.
- **Dependencies:** edit `requirements.txt`, then `make lock`.

## Commits

Conventional-style prefixes (`fix:`, `feat:`, `chore:`, `docs:`, `test:`)
with a body that explains the reason for the change.
