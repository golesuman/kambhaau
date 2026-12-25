-- postgis, pg_trgm and uuid-ossp come with the base image (PostgreSQL contrib);
-- pgvector and pg_uuidv7 are added by ops/postgres/Dockerfile. The Django
-- migration 0002 uses the same IF NOT EXISTS statements, so running this here
-- only helps fresh volumes. These extensions are created on the primary and
-- replicate physically to the standby.
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS pg_uuidv7;
