#!/bin/sh
# Post-deploy smoke test for a running bot container.
#
#   sh scripts/smoke.sh                         # container from docker-compose.yml
#   CONTAINER=vsb_bot-bot-1 URL=https://sso.example.org sh scripts/smoke.sh
#
# Checks, in order: the container is running (and healthy if it has a
# healthcheck), the bot logged in to Discord and synced its commands, no
# traceback since start, and the web server answers /health.
set -eu

CONTAINER="${CONTAINER:-$(docker compose ps -q bot 2>/dev/null || true)}"
URL="${URL:-http://127.0.0.1:${BOT_PORT:-8080}}"
TIMEOUT="${TIMEOUT:-90}"

fail() { echo "FAIL: $*" >&2; exit 1; }
ok() { echo "ok:   $*"; }

[ -n "$CONTAINER" ] || fail "no container (set CONTAINER=...)"

state=$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null) || fail "container $CONTAINER not found"
[ "$state" = "running" ] || fail "container is $state"
ok "container running"

deadline=$(( $(date +%s) + TIMEOUT ))
until docker logs "$CONTAINER" 2>&1 | grep -q "Logged in as"; do
  [ "$(date +%s)" -lt "$deadline" ] || fail "no 'Logged in as' within ${TIMEOUT}s"
  sleep 2
done
ok "logged in to Discord"

until docker logs "$CONTAINER" 2>&1 | grep -q "Synced .* slash command"; do
  [ "$(date +%s)" -lt "$deadline" ] || fail "slash commands not synced within ${TIMEOUT}s"
  sleep 2
done
ok "slash commands synced"

if docker logs "$CONTAINER" 2>&1 | grep -q "Traceback (most recent call last)"; then
  docker logs "$CONTAINER" 2>&1 | grep -B2 -A12 "Traceback (most recent call last)" | tail -n 30 >&2
  fail "traceback in logs"
fi
ok "no traceback"

health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$CONTAINER")
if [ -n "$health" ]; then
  until [ "$(docker inspect -f '{{.State.Health.Status}}' "$CONTAINER")" = "healthy" ]; do
    [ "$(date +%s)" -lt "$deadline" ] || fail "container not healthy within ${TIMEOUT}s"
    sleep 2
  done
  ok "docker healthcheck healthy"
fi

body=$(curl -fsS --max-time 10 "$URL/health") || fail "GET $URL/health failed"
echo "$body" | grep -q '"ok"' || fail "unexpected /health body: $body"
ok "GET $URL/health"

echo "smoke test passed"
