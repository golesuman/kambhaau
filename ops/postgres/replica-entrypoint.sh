#!/usr/bin/env bash
# Standby entrypoint for the compose "replica" profile (runs as root, like the
# official postgres image entrypoint).
#
# - Waits for the primary to accept connections.
# - On an empty PGDATA runs pg_basebackup -R (writes standby.signal and
#   primary_conninfo) exactly once; on restart with existing data it just starts
#   postgres again, so the init step is idempotent.
# - Provides the replication password through a 0600 PGPASSFILE instead of
#   arguments, logs, or primary_conninfo, so the secret is never echoed.
set -Eeuo pipefail

PRIMARY_HOST="${POSTGRES_PRIMARY_HOST:-postgres-primary}"
PRIMARY_PORT="${POSTGRES_PRIMARY_PORT:-5432}"
REPL_USER="${POSTGRES_REPLICATION_USER:-replicator}"
PGDATA="${PGDATA:-/var/lib/postgresql/data}"
PGPASSFILE="${PGPASSFILE:-/var/lib/postgresql/.pgpass}"
export PGPASSFILE

: "${POSTGRES_REPLICATION_PASSWORD:?POSTGRES_REPLICATION_PASSWORD is required for pg_basebackup}"

echo "Waiting for primary ${PRIMARY_HOST}:${PRIMARY_PORT} ..."
until pg_isready -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -q; do
  sleep 2
done

# libpq reads this file for both pg_basebackup and the WAL receiver started by
# the postgres server (PGPASSFILE is exported and inherited). A wildcard
# database entry covers replication="database" style connections too.
umask 077
mkdir -p "$(dirname "$PGPASSFILE")"
{
  echo "${PRIMARY_HOST}:${PRIMARY_PORT}:replication:${REPL_USER}:${POSTGRES_REPLICATION_PASSWORD}"
  echo "${PRIMARY_HOST}:${PRIMARY_PORT}:*:${REPL_USER}:${POSTGRES_REPLICATION_PASSWORD}"
} > "$PGPASSFILE"
chown postgres:postgres "$(dirname "$PGPASSFILE")" 2>/dev/null || true
chown postgres:postgres "$PGPASSFILE" 2>/dev/null || true
chmod 600 "$PGPASSFILE"

if [ ! -s "${PGDATA}/PG_VERSION" ]; then
  echo "Initializing replica with pg_basebackup from ${PRIMARY_HOST}:${PRIMARY_PORT} ..."
  mkdir -p "$PGDATA"
  chown -R postgres:postgres "$PGDATA"
  chmod 700 "$PGDATA"
  if ! gosu postgres env PGPASSFILE="$PGPASSFILE" pg_basebackup \
      -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U "$REPL_USER" \
      -D "$PGDATA" -Fp -Xs -P -R --checkpoint=fast; then
    echo "pg_basebackup failed; clearing the partial data directory so the next start retries" >&2
    find "$PGDATA" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
    exit 1
  fi
  chown -R postgres:postgres "$PGDATA"
  echo "pg_basebackup complete; standby.signal and primary_conninfo are in place."
else
  echo "Replica data directory already initialized; starting standby."
fi

# Hand over to the official entrypoint: with an existing PGDATA it skips initdb
# and starts postgres as the postgres user.
exec docker-entrypoint.sh postgres -c hot_standby=on
