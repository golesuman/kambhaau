# PostgreSQL 16 with pgvector prebuilt, PostGIS from PGDG, and pg_uuidv7.
# pg_trgm and uuid-ossp ship with PostgreSQL contrib.
# Used for both postgres-primary and postgres-replica so primary and standby
# always run the same binaries; extensions are created on the primary and
# replicate physically to the standby.
FROM pgvector/pgvector:pg16

ARG PGUUIDV7_VERSION=1.8.0

# pg_uuidv7 is compiled from source with PGXS so the image is architecture
# independent (no prebuilt x86_64 .so copied in).
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates curl \
        postgresql-16-postgis-3 \
        build-essential postgresql-server-dev-16; \
    curl -fsSL "https://github.com/fboulnois/pg_uuidv7/archive/refs/tags/v${PGUUIDV7_VERSION}.tar.gz" \
        -o /tmp/pg_uuidv7.tar.gz; \
    mkdir -p /tmp/pg_uuidv7; \
    tar -xzf /tmp/pg_uuidv7.tar.gz -C /tmp/pg_uuidv7 --strip-components=1; \
    make -C /tmp/pg_uuidv7; \
    make -C /tmp/pg_uuidv7 install; \
    rm -rf /tmp/pg_uuidv7 /tmp/pg_uuidv7.tar.gz; \
    apt-get purge -y --auto-remove build-essential postgresql-server-dev-16 curl; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# Primary first-init scripts: extensions + replication role/pg_hba.
COPY init/ /docker-entrypoint-initdb.d/
RUN chmod +x /docker-entrypoint-initdb.d/*.sh

# Standby entrypoint used by the compose "replica" profile.
COPY replica-entrypoint.sh /usr/local/bin/kambhaau-replica-entrypoint.sh
RUN chmod +x /usr/local/bin/kambhaau-replica-entrypoint.sh
