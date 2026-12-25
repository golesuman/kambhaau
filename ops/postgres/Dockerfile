# PostgreSQL 16 with pgvector prebuilt, PostGIS from PGDG, and pg_uuidv7.
# pg_trgm and uuid-ossp ship with PostgreSQL contrib.
# Used for both postgres-primary and postgres-replica so primary and standby
# always run the same binaries; extensions are created on the primary and
# replicate physically to the standby.
FROM pgvector/pgvector:pg16

ARG PGUUIDV7_VERSION=1.8.0

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates curl postgresql-16-postgis-3; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# uuid_generate_v7() gives time-ordered UUIDs with better B-tree index locality.
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl; \
    cd /tmp; \
    curl -fsSLO "https://github.com/fboulnois/pg_uuidv7/releases/download/v${PGUUIDV7_VERSION}/pg_uuidv7.tar.gz"; \
    curl -fsSLO "https://github.com/fboulnois/pg_uuidv7/releases/download/v${PGUUIDV7_VERSION}/SHA256SUMS"; \
    grep 'pg_uuidv7.tar.gz' SHA256SUMS | sha256sum -c -; \
    tar xf pg_uuidv7.tar.gz; \
    cp 16/pg_uuidv7.so "$(pg_config --pkglibdir)"; \
    cp pg_uuidv7--1.8.sql pg_uuidv7.control "$(pg_config --sharedir)/extension"; \
    rm -rf /tmp/16 /tmp/pg_uuidv7.tar.gz /tmp/SHA256SUMS /tmp/pg_uuidv7--1.8.sql /tmp/pg_uuidv7.control; \
    apt-get purge -y --auto-remove curl; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# Primary first-init scripts: extensions + replication role/pg_hba.
COPY init/ /docker-entrypoint-initdb.d/
RUN chmod +x /docker-entrypoint-initdb.d/*.sh

# Standby entrypoint used by the compose "replica" profile.
COPY replica-entrypoint.sh /usr/local/bin/kambhaau-replica-entrypoint.sh
RUN chmod +x /usr/local/bin/kambhaau-replica-entrypoint.sh
