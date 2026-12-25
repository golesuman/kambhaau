#!/usr/bin/env bash
# Primary-only first-init script (docker-entrypoint-initdb.d semantics: runs
# once on a fresh PGDATA). Creates the streaming replication role and allows
# replication connections from the Compose network.
set -Eeuo pipefail

export POSTGRES_REPLICATION_USER="${POSTGRES_REPLICATION_USER:-replicator}"
: "${POSTGRES_REPLICATION_PASSWORD:?POSTGRES_REPLICATION_PASSWORD is required to create the replication role}"

# \getenv keeps the password out of the psql argv/process list.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'EOSQL'
\getenv repl_user POSTGRES_REPLICATION_USER
\getenv repl_password POSTGRES_REPLICATION_PASSWORD
SELECT format('CREATE ROLE %I WITH REPLICATION LOGIN PASSWORD %L', :'repl_user', :'repl_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'repl_user') \gexec
SELECT format('ALTER ROLE %I WITH REPLICATION LOGIN PASSWORD %L', :'repl_user', :'repl_password') \gexec
EOSQL

PG_HBA="${PGDATA}/pg_hba.conf"
if ! grep -q "kambhaau-replication" "$PG_HBA"; then
  echo "host replication ${POSTGRES_REPLICATION_USER} all scram-sha-256 # kambhaau-replication" >> "$PG_HBA"
fi

echo "Replication role '${POSTGRES_REPLICATION_USER}' ready; pg_hba.conf allows replication from the Compose network."
