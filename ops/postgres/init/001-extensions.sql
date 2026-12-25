-- postgis, pg_trgm and uuid-ossp come with the base image (PostgreSQL contrib);
-- pgvector and pg_uuidv7 are built into this image by ops/postgres/Dockerfile.
-- The Django migration 0002 uses the same IF NOT EXISTS / CREATE OR REPLACE
-- statements, so running this here only helps fresh volumes. These objects are
-- created on the primary and replicate physically to the standby.
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS pg_uuidv7;

-- Alias helper (defined identically in Django migration 0002): JSONB array of
-- strings -> space-joined text; non-array JSONB values yield '' instead of
-- erroring so the generated search_tsv column and trigram alias index stay safe.
CREATE OR REPLACE FUNCTION kambhaau_alias_text(aliases JSONB)
RETURNS TEXT LANGUAGE sql IMMUTABLE PARALLEL SAFE
AS $$
    SELECT CASE WHEN jsonb_typeof(aliases) = 'array'
        THEN COALESCE((
            SELECT string_agg(elem, ' ' ORDER BY ord)
            FROM jsonb_array_elements_text(aliases) WITH ORDINALITY AS t(elem, ord)
        ), '')
        ELSE ''
    END
$$;
