"""PostgreSQL-only objects: extensions, generated tsvector, geo/vector columns,
and every named index from the original DDL that Django cannot express.

The migration is vendor-guarded: on SQLite (tests/local) it is a no-op so the
test database migrates cleanly. Objects created here:

- extensions: postgis, pg_trgm, vector, "uuid-ossp", pg_uuidv7 (all IF NOT EXISTS)
- ``uuid_generate_v7()`` defaults on all six primary keys (parity with the DDL)
- ``kambhaau_alias_text(jsonb)`` IMMUTABLE helper for the JSONB aliases field
- ``shops.location GEOGRAPHY(Point, 4326)`` backfilled from lat/lng, kept in sync
  by the ``trg_shops_location`` trigger, plus the GIST index ``idx_shops_location``
- ``canonical_products.search_tsv`` STORED generated column + GIN/trigram indexes
- ``canonical_products.search_embedding VECTOR(768)`` + HNSW index (placeholder
  column for phase-2 embeddings; Django has no native pgvector field)
- Postgres-flavoured indexes whose shape Django migrations do not express
  (INCLUDE covering index); portable indexes already exist from 0001 and are
  re-declared with IF NOT EXISTS for DDL parity.

Physical standby note: the replica receives all of this through WAL replay from
``pg_basebackup``; migrations only ever run against the primary.
"""

from __future__ import annotations

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

UP_SQL: tuple[str, ...] = (
    # --- Extensions (provided by ops/postgres/Dockerfile) --------------------
    "CREATE EXTENSION IF NOT EXISTS postgis",
    "CREATE EXTENSION IF NOT EXISTS pg_trgm",
    "CREATE EXTENSION IF NOT EXISTS vector",
    'CREATE EXTENSION IF NOT EXISTS "uuid-ossp"',
    "CREATE EXTENSION IF NOT EXISTS pg_uuidv7",
    # --- UUIDv7 defaults (app inserts explicit UUIDv7 values too) -----------
    "ALTER TABLE users ALTER COLUMN id SET DEFAULT uuid_generate_v7()",
    "ALTER TABLE shops ALTER COLUMN id SET DEFAULT uuid_generate_v7()",
    "ALTER TABLE canonical_products ALTER COLUMN id SET DEFAULT uuid_generate_v7()",
    "ALTER TABLE shop_prices ALTER COLUMN id SET DEFAULT uuid_generate_v7()",
    "ALTER TABLE price_history ALTER COLUMN id SET DEFAULT uuid_generate_v7()",
    "ALTER TABLE ingestion_jobs ALTER COLUMN id SET DEFAULT uuid_generate_v7()",
    # --- Alias helper: JSONB array of strings -> space-joined text ----------
    # Non-array JSONB (scalar/null) yields '' instead of erroring, so the
    # generated search_tsv column and trigram alias index stay safe.
    """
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
    $$
    """,
    # --- shops.location GEOGRAPHY(Point, 4326) + trigger + GIST -------------
    "ALTER TABLE shops ADD COLUMN IF NOT EXISTS location GEOGRAPHY(Point, 4326)",
    """
    UPDATE shops
    SET location = ST_SetSRID(ST_MakePoint(lng, lat), 4326)::geography
    WHERE location IS NULL
    """,
    """
    CREATE OR REPLACE FUNCTION kambhaau_sync_shop_location()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        NEW.location := ST_SetSRID(ST_MakePoint(NEW.lng, NEW.lat), 4326)::geography;
        RETURN NEW;
    END;
    $$
    """,
    "DROP TRIGGER IF EXISTS trg_shops_location ON shops",
    """
    CREATE TRIGGER trg_shops_location
    BEFORE INSERT OR UPDATE OF lat, lng ON shops
    FOR EACH ROW EXECUTE FUNCTION kambhaau_sync_shop_location()
    """,
    "ALTER TABLE shops ALTER COLUMN location SET NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_shops_location ON shops USING GIST (location)",
    # --- canonical_products generated tsvector + embedding placeholder ------
    """
    ALTER TABLE canonical_products
    ADD COLUMN IF NOT EXISTS search_tsv tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', COALESCE(name_en, '')), 'A') ||
        setweight(to_tsvector('simple', COALESCE(brand, '')), 'B') ||
        setweight(to_tsvector('simple', COALESCE(category, '')), 'C') ||
        setweight(to_tsvector('simple', COALESCE(name_ne, '')), 'A') ||
        setweight(to_tsvector('simple', kambhaau_alias_text(aliases)), 'B')
    ) STORED
    """,
    "ALTER TABLE canonical_products ADD COLUMN IF NOT EXISTS search_embedding VECTOR(768)",
    # --- Search indexes ------------------------------------------------------
    "CREATE INDEX IF NOT EXISTS idx_products_tsv ON canonical_products USING GIN (search_tsv)",
    "CREATE INDEX IF NOT EXISTS idx_products_name_trgm ON canonical_products USING GIN (name_en gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS idx_products_name_ne_trgm ON canonical_products USING GIN (name_ne gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS idx_canonical_products_name_en ON canonical_products (name_en)",
    "CREATE INDEX IF NOT EXISTS idx_products_aliases_trgm ON canonical_products USING GIN (kambhaau_alias_text(aliases) gin_trgm_ops)",
    "CREATE INDEX IF NOT EXISTS idx_products_embedding ON canonical_products USING HNSW (search_embedding vector_cosine_ops)",
    # --- Price / job / shop indexes (portable ones already exist from 0001) -
    "CREATE INDEX IF NOT EXISTS idx_shop_prices_product ON shop_prices (product_id) WHERE in_stock = TRUE",
    "CREATE INDEX IF NOT EXISTS idx_shop_prices_shop ON shop_prices (shop_id)",
    "CREATE INDEX IF NOT EXISTS idx_shop_prices_verified_at ON shop_prices (verified_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_shop_prices_shop_product ON shop_prices (shop_id, product_id) INCLUDE (price_npr, verified_at) WHERE in_stock = TRUE",
    "CREATE INDEX IF NOT EXISTS idx_price_history_lookup ON price_history (shop_id, product_id, recorded_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_user ON ingestion_jobs (user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_shops_active ON shops (is_active) WHERE is_active = TRUE",
)

DOWN_SQL: tuple[str, ...] = (
    "DROP TRIGGER IF EXISTS trg_shops_location ON shops",
    "DROP FUNCTION IF EXISTS kambhaau_sync_shop_location()",
    "DROP INDEX IF EXISTS idx_shops_location",
    "DROP INDEX IF EXISTS idx_products_tsv",
    "DROP INDEX IF EXISTS idx_products_name_trgm",
    "DROP INDEX IF EXISTS idx_products_name_ne_trgm",
    "DROP INDEX IF EXISTS idx_products_aliases_trgm",
    "DROP INDEX IF EXISTS idx_products_embedding",
    "DROP INDEX IF EXISTS idx_shop_prices_shop_product",
    "ALTER TABLE shops DROP COLUMN IF EXISTS location",
    "ALTER TABLE canonical_products DROP COLUMN IF EXISTS search_tsv",
    "ALTER TABLE canonical_products DROP COLUMN IF EXISTS search_embedding",
    "DROP FUNCTION IF EXISTS kambhaau_alias_text(JSONB)",
    "ALTER TABLE users ALTER COLUMN id DROP DEFAULT",
    "ALTER TABLE shops ALTER COLUMN id DROP DEFAULT",
    "ALTER TABLE canonical_products ALTER COLUMN id DROP DEFAULT",
    "ALTER TABLE shop_prices ALTER COLUMN id DROP DEFAULT",
    "ALTER TABLE price_history ALTER COLUMN id DROP DEFAULT",
    "ALTER TABLE ingestion_jobs ALTER COLUMN id DROP DEFAULT",
)


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    for statement in UP_SQL:
        schema_editor.execute(statement)


def backwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    for statement in DOWN_SQL:
        schema_editor.execute(statement)


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
