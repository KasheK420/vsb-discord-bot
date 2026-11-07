# Operations

How the bot is built, deployed, stopped, backed up and kept up to date in
production. The examples use a single Docker host with a shared PostgreSQL
container; adapt names to your setup.

## Runtime at a glance

| Piece | Details |
| --- | --- |
| Image | `python:3.11-slim`, runs as uid `10001`, dependencies from `requirements.lock` |
| Process | `python -m bot.main` (Discord gateway + aiohttp web server on port 80) |
| Health | `GET /health` → `{"status": "ok"}`; also the image `HEALTHCHECK` |
| Database | PostgreSQL 15, one database; each module creates its own tables |
| Public URL | Only the web server is exposed (CAS callback), behind a reverse proxy |
| Writable paths | `/app` (log file, health message id) and `/app/logs` (volume) |

## Configuration

Copy `.env.example` to `.env`. Required: `DISCORD_BOT_TOKEN`,
`DISCORD_GUILD_ID`, `CAS_STATE_SECRET`, `DB_PASSWORD`. Every other variable has
a default in [`bot/utils/config.py`](../bot/utils/config.py).

- `CAS_STATE_SECRET` signs the state of pending CAS logins. Generate it with
  `openssl rand -hex 32`. Without it the bot uses a per-process random secret,
  so logins in progress do not survive a restart. It is never derived from the
  bot token.
- `MOD_DRY_RUN=true` (the default) makes moderation log what it would do
  without acting. Turn it off once the rules look right.
- After changing `.env`, recreate the container
  (`docker compose up -d --force-recreate bot`); `docker restart` keeps the
  old environment.

## Deploying

CI builds `kashek420/vsb_bot:<sha7>` (and `:PROD`) for every push to `main`.
Pull requests only build the image (amd64, no push), so a broken Dockerfile or
lockfile fails before merge.

Production pins an exact tag in a compose override and has no auto-updater:

```sh
cd /opt/vsb-bot
mkdir -p deployments/$(date -u +%Y%m%d)-<sha7>
cp docker-compose.override.yml deployments/$(date -u +%Y%m%d)-<sha7>/
sed -i 's#vsb_bot:<old>#vsb_bot:<sha7>#' docker-compose.override.yml
docker compose pull bot && docker compose up -d --force-recreate bot
CONTAINER=<container> URL=https://<public host> sh scripts/smoke.sh
```

[`scripts/smoke.sh`](../scripts/smoke.sh) checks that the container is running
and healthy, the bot logged in and synced its slash commands, there is no
traceback in the log, and `/health` answers. Roll back by restoring the saved
override and running `up -d --force-recreate bot` again.

The bind-mounted log directory must belong to uid 10001
(`chown -R 10001:10001 <host log dir>`).

## Shutdown

`docker stop` sends SIGTERM and waits 10 s. `VSBBot.close()` is idempotent
(the signal handler and `main()` both await the same shutdown) and runs:

1. "Bot shutting down" log embed, web server stop.
2. Moderation loops and the AI model-refresh loop stop.
3. Cogs unload (4 s budget in total, at most 2 s per cog; a stuck cog is
   skipped, never awaited forever).
4. `background.drain()`: pending fire-and-forget tasks get 2 s, the rest are
   cancelled.
5. Config polling stops and the database log sink flushes.
6. The gateway closes, and only then the database pool.

A clean stop logs `Shutdown: cogs unloaded`, `Shutdown: gateway and database
closed` and `Bot shutdown complete`, and takes about 2.5 s.

## Database schema

There are no migration files. Every query module owns an idempotent
`ensure_schema()` (`CREATE … IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`) that
runs at startup; `CoreSchemaQueries` creates the verification tables. An
integration test boots every `ensure_schema()` twice on an empty database and
runs the whole verification write path, so a fresh install works.

The web admin panel shares the database; the contract is in
[2026-07-28-db-kontrakt-web.md](2026-07-28-db-kontrakt-web.md) and the control
queues in [2026-07-28-kontrakt-ovladani.md](2026-07-28-kontrakt-ovladani.md).

## Backups

The database contains personal data of students (names and university logins),
so back it up and test restores. Production runs a daily systemd timer that:

- dumps every database with `pg_dump -Fc` plus `pg_dumpall --globals-only`,
- verifies each dump with `pg_restore --list`,
- writes `SHA256SUMS`, keeps 14 days and touches a `last-success` marker.

Restore drill (into a throwaway database):

```sh
docker exec -u postgres <pg container> createdb restore_test
docker exec -i -u postgres <pg container> pg_restore --no-owner --no-privileges \
  -d restore_test < <backup dir>/db.dump
# compare table and row counts with production, then:
docker exec -u postgres <pg container> dropdb restore_test
```

Keep a copy off the host as well.

## Dependencies

- `requirements.txt`: hand-maintained lower bounds.
- `requirements.lock`: exact versions with hashes, resolved for CPython 3.11 on
  every platform. The image and CI install from it with `--require-hashes`.
- After editing `requirements.txt`, or to upgrade, run `make lock`
  (`sh scripts/lock-deps.sh [--upgrade]`, needs Docker). CI fails when the lock
  no longer matches `requirements.txt`.
- Dev tools are pinned in `requirements-dev.txt`; pre-commit hooks use the
  same versions.

## Background work in code

- Never drop the result of `asyncio.create_task()`; asyncio keeps only a weak
  reference and an exception would be lost. Use
  `bot.utils.background.spawn(coro, name=...)`, or store long-running loops on
  the object and cancel them in `stop()` / `cog_unload()`.
- Pillow rendering (rank, welcome and Hall of Fame cards) runs in
  `asyncio.to_thread`; only network I/O happens on the event loop.
- Prefer `asyncio.timeout()` over `asyncio.wait_for()` around waits that can
  be cancelled: on Python 3.11 `wait_for` can swallow a cancellation.

## Local development on Windows

- Install with `PYTHONUTF8=1` set; the `kupiapi` build otherwise fails to
  decode its README in the legacy code page.
- Never write source files with PowerShell `Set-Content` / `Out-File`: they add
  a BOM and change line endings. `.gitattributes` normalises to LF.
