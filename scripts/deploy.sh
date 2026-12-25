#!/usr/bin/env bash
# Server-side deploy for the KamBhaau Django stack (idempotent).
# Run from the repository checkout on the server after updating the working
# tree (the GitHub workflow runs `git fetch/reset --hard origin/main` first).
#
# Assumptions:
#   - Docker Engine + Compose plugin (v2) are installed and usable by this user
#     (see scripts/server-bootstrap.sh).
#   - `.env` exists in the repository root (gitignored; never committed).
#   - ENABLE_REPLICA=1 (environment or .env) adds the compose "replica" profile.
set -euo pipefail

cd "$(dirname "$0")/.."

if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker is not installed; run scripts/server-bootstrap.sh on the server first" >&2
  exit 1
fi
if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  echo "ERROR: the docker compose plugin is required" >&2
  exit 1
fi

if [ ! -f .env ]; then
  echo "ERROR: missing .env in $(pwd); copy .env.production.example to .env and fill in the values" >&2
  exit 1
fi

read_env_value() {
  local key="$1" default="${2:-}"
  local value
  value="$(grep -E "^${key}=" .env | tail -n 1 | cut -d= -f2- || true)"
  echo "${value:-$default}"
}

# Explicit environment wins over .env so the workflow can override if needed.
ENABLE_REPLICA="${ENABLE_REPLICA:-$(read_env_value ENABLE_REPLICA 0)}"
WEB_HOST_PORT="${WEB_HOST_PORT:-$(read_env_value WEB_HOST_PORT 8000)}"

PROFILE_ARGS=()
if [ "$ENABLE_REPLICA" = "1" ]; then
  PROFILE_ARGS=(--profile replica)
  echo "Read replica profile enabled (ENABLE_REPLICA=1)"
fi

echo "==> Pulling base images (best effort; the postgres image is built locally)"
"${COMPOSE[@]}" "${PROFILE_ARGS[@]}" pull redis || true
"${COMPOSE[@]}" "${PROFILE_ARGS[@]}" pull postgres-primary || true

echo "==> Starting PostgreSQL primary and Redis"
"${COMPOSE[@]}" "${PROFILE_ARGS[@]}" up -d --build postgres-primary redis

echo "==> Applying migrations on the primary"
# `web` defaults to config.settings.production and migrates only the primary
# ("default"); the replica receives schema changes through WAL replay.
"${COMPOSE[@]}" "${PROFILE_ARGS[@]}" run --rm web python manage.py migrate --noinput

echo "==> Starting the remaining services"
"${COMPOSE[@]}" "${PROFILE_ARGS[@]}" up -d --build

echo "==> Service status"
"${COMPOSE[@]}" "${PROFILE_ARGS[@]}" ps

echo "==> Health check on http://127.0.0.1:${WEB_HOST_PORT}/health"
# Production sets SECURE_SSL_REDIRECT=true; sending X-Forwarded-Proto mimics
# the TLS-terminating proxy so the loopback probe gets a 200 without relaxing
# the production setting.
HEALTH_STATUS="$(curl -sS -o /dev/null -w '%{http_code}' \
  -H 'X-Forwarded-Proto: https' \
  --retry 12 --retry-delay 3 --retry-connrefused --max-time 10 \
  "http://127.0.0.1:${WEB_HOST_PORT}/health" || true)"
if [ "$HEALTH_STATUS" != "200" ]; then
  echo "ERROR: health check failed (HTTP ${HEALTH_STATUS:-none})" >&2
  "${COMPOSE[@]}" "${PROFILE_ARGS[@]}" logs --tail=60 web >&2 || true
  exit 1
fi

if [ "$ENABLE_REPLICA" = "1" ]; then
  echo "==> Replica streaming check (warning only, never fails the deploy)"
  REPLICATION_STATUS=""
  for attempt in 1 2 3 4 5; do
    REPLICATION_STATUS="$("${COMPOSE[@]}" "${PROFILE_ARGS[@]}" exec -T postgres-primary \
      sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "SELECT client_addr, state, sync_state FROM pg_stat_replication;"' \
      2>/dev/null || true)"
    if [ -n "$REPLICATION_STATUS" ]; then
      echo "Replication streaming:"
      echo "$REPLICATION_STATUS"
      break
    fi
    echo "Waiting for the replica to start streaming (attempt ${attempt}/5)..."
    sleep 3
  done
  if [ -z "$REPLICATION_STATUS" ]; then
    echo "WARNING: no streaming replica reported by pg_stat_replication yet;" >&2
    echo "         inspect with: docker compose --profile replica logs postgres-replica" >&2
  fi
fi

echo "Deploy complete."
