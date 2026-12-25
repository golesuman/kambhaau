# KamBhaau — API contract (Django + DRF port)

This is the Django/DRF restatement of the original KamBhaau backend contract.
Shapes, status codes, constants, and the error envelope are unchanged; only the
implementation mapping differs (DRF serializers instead of Pydantic, custom
managers instead of SQLAlchemy, sync views).

## Runtime and ports

| Service | Port | Notes |
| --- | --- | --- |
| Django web (`web`) | 8000 (`/health`, `/api/v1/*`) | Gunicorn `config.wsgi:application`, production settings |
| PostgreSQL primary (`postgres-primary`) | 5432 (Compose maps `127.0.0.1:5432`) | `postgis`, `pg_trgm`, `vector`, `uuid-ossp`, `pg_uuidv7` |
| PostgreSQL replica (`postgres-replica`, profile `replica`) | 5432 (Compose maps `127.0.0.1:5433`) | streaming standby; optional |
| Redis (`redis`) | 6379 (Compose maps `127.0.0.1:6379`) | optional Redis GEO read index |
| Caddy (`caddy`, profile `caddy`) | 80 / 443 | optional HTTPS reverse proxy |

Environment variables and settings modules are documented in the README and
`.env.example` / `.env.production.example`. `manage.py` defaults to
`config.settings.local`; WSGI/ASGI and the container use
`config.settings.production`; pytest uses `config.settings.test`.

## Conventions

- Timestamps: ISO-8601 UTC. Money: NPR numbers (optimizer output rounded to 2dp).
- IDs: canonical hyphenated UUIDv7 strings (DB defaults `uuid_generate_v7()`,
  app-side `uuid-utils` `uuid7()`). Request body IDs are validated as UUIDs;
  malformed IDs return 422.
- Error envelope for every error, including 404 from URL resolution:

```json
{"error": {"code": "validation_failed", "message": "Request validation failed",
           "details": [{"field": "q", "reason": "This field is required."}]}}
```

| Status | `error.code` | When |
| --- | --- | --- |
| 401 | `unauthorized` | reserved |
| 403 | `forbidden` | admin token missing/wrong when a token is configured |
| 404 | `not_found` | unknown route, unknown job |
| 405 | `method_not_allowed` | wrong HTTP method |
| 409 | `conflict` | reserved |
| 413 | `payload_too_large` | `Content-Length` exceeds `MAX_REQUEST_BODY_BYTES` (rejected before parsing by `PayloadTooLargeMiddleware`), upload exceeds `MAX_UPLOAD_BYTES` (in-view), or a body without `Content-Length` exceeds Django's `DATA_UPLOAD_MAX_MEMORY_SIZE` (`handler400`) |
| 415 | `unsupported_media_type` | upload MIME not allowed, or unsupported request content type |
| 422 | `validation_failed` | DRF validation error, malformed JSON, confirm state errors, lat/lng mismatch, unknown FK references (pre-validated with field details or a generic `IntegrityError` message) |
| 503 | `service_unavailable` | `ADMIN_TOKEN` unset and `ALLOW_INSECURE_DEV=false` |

Other statuses map to `http_error`. DRF raises 400 for validation; the exception
handler maps DRF `ValidationError` and `ParseError` to **422** with field/reason
details. Additional `error.details` entries are `{"field", "reason"}` strings;
list errors are indexed (`"0.shop_id"`). `handler400` maps Django's
`RequestDataTooBig` to the 413 envelope; other 400s use `http_error` (the
status→code map has no 400 entry, matching the original fallback).
`IntegrityError` escaping view pre-validation maps to a generic 422
(`Request references an invalid or conflicting record`) with no SQL details.

CORS: origins from `CORS_ORIGINS`; methods `GET, POST, OPTIONS`; allowed headers
`Content-Type, X-Admin-Token`; credentials disabled.

## Endpoints

### 1. `GET /health` and `GET /api/v1/health`

→ `200 {"status": "ok"}`. No auth, no database access.

### 2. `GET /api/v1/search`

Query parameters:

| Param | Rules |
| --- | --- |
| `q` | required, 1–120 chars |
| `lat` | optional, −90..90; must be supplied together with `lng` (else 422) |
| `lng` | optional, −180..180 |
| `radius_km` | optional, `0 < radius_km <= 10`; defaults to `DEFAULT_RADIUS_KM` (3.0) when coordinates are supplied |
| `limit` | optional integer 1–20 (default 20) |

→ `{"query": string, "results": [{"id", "name_en", "name_ne", "brand", "category", "unit_value", "unit_type", "score", "min_nearby_price_npr"}]}`

- Scoring: `normalize` (NFKD + casefold + whitespace collapse), `similarity`
  (exact `1.0`, query-in-candidate `0.95`, candidate-in-query `0.9`, else
  `SequenceMatcher.ratio()`), best over `name_en`, `name_ne`, `brand`, aliases.
  Candidates below the `0.25` floor are dropped; sorted `(-score, name_en)`;
  fetch overfetches `limit × 3`.
- Backends: `SEARCH_BACKEND=postgres` (default) runs prefix `to_tsquery('simple', ...)`
  on `search_tsv` first, falling back to pg_trgm `%` (`pg_trgm.similarity_threshold=0.25`)
  only on a miss; `SEARCH_BACKEND=meilisearch` probes the index lazily per worker
  process (`GET /indexes/canonical_products`, cached) and falls back to Postgres
  on any error. On SQLite (tests/local) the queryset prefilters in Python with the
  same `product_score >= 0.25` rule used for ranking (normalized names, brand and
  JSON aliases), so typo tolerance behaves like the trigram fallback.
- `min_nearby_price_npr`: lowest in-stock price among shops within the radius
  (`radius_km` or default) for the final page only; `null` without coordinates.
- Cache: in-process, `SEARCH_CACHE_TTL_SECONDS` (default 15, `0` disables), max
  512 entries FIFO, key `(q, lat, lng, radius_km, limit)`.

### 3. `GET /api/v1/shops/nearby`

Query: `lat` (required −90..90), `lng` (required −180..180), `radius_km`
(optional `0 < r <= 10`, default 3.0).

→ `{"shops": [{"id", "name", "ward_or_area", "lat", "lng", "distance_km", "is_verified_merchant"}]}`
ordered by distance ascending (then id). Only `is_active=True` shops.

- Postgres: PostGIS `ST_DWithin` + `ST_Distance` on `shops.location`
  (`GEOGRAPHY(Point,4326)`), GIST index `idx_shops_location`.
- `GEO_BACKEND=redis`: tries the Redis GEO read index; on any error or empty hit
  falls back to PostGIS.
- SQLite (tests/local): haversine filter + sort, `distance_km` rounded to 3dp.

### 4. `POST /api/v1/basket/optimize`

Request:

```json
{
  "user_lat": 27.67, "user_lng": 85.32, "radius_km": 3.0,
  "travel_mode": "walking|motorbike|public_transport|car",
  "allow_split_stops": true,
  "items": [{"product_id": "uuid", "qty": 2}]
}
```

Rules: `user_lat` −90..90, `user_lng` −180..180, `0 < radius_km <= 10` (default
3.0), `qty > 0`, 1–100 items, all numbers finite. `product_id` must be a UUID.

Response:

```json
{
  "results": [{
    "shop": {"id", "name", "ward_or_area", "lat", "lng", "is_verified_merchant"},
    "lines": [{"product_id", "name_en", "name_ne", "qty", "unit_price", "line_total", "is_stale"}],
    "item_subtotal": 400.0, "round_trip_km": 0.4, "travel_cost": 1.81,
    "total_landed_cost_npr": 401.81
  }],
  "partial_options": [{
    "shop": {...}, "lines": [...],
    "missing_items": [{"product_id", "name_en", "name_ne"}],
    "missing_count": 1, "item_subtotal": 100.0, "total_landed_cost_npr": 101.8
  }],
  "best_split": null,
  "routing": "osrm | haversine_fallback",
  "count": 1
}
```

- `results`: shops stocking **every** item, ascending by `total_landed_cost_npr`
  (ties by shop id). `total_landed_cost_npr = item_subtotal + travel_cost`,
  rounded to 2dp.
- `partial_options`: at most **5** shops missing items, sorted by
  `(missing_count, item_subtotal, shop_id)`; never mixed into `results`.
- `best_split` (only when `allow_split_stops` is true): best pair of `eligible`
  shops (each may be partial) that jointly covers all items, each item assigned
  to the cheaper stop (tie → first shop). At most 2 stops; `null` when no pair
  covers the basket. `savings_npr = best complete single total − split total`
  (rounded), or `0.0` when no complete single-mart option exists. Candidate
  pairs are sorted by item subtotal and routing is skipped once a candidate's
  subtotal cannot beat the best split total so far (travel is never negative).
- Travel model (locked constants, NPR): `walking` Rs 0/km with candidate radius
  capped at **1.5 km**; `motorbike` Rs 4.5/km; `public_transport` **Rs 20 flat**
  round trip; `car` Rs 18/km. Rates multiply the round-trip route distance.
- Routing: default `ROUTING_PROVIDER=haversine` produces
  `haversine_km × 2 × 1.35` per leg without external calls and reports
  `routing="haversine_fallback"`. `ROUTING_PROVIDER=osrm` calls OSRM with a
  timeout and falls back to the same formula on failure. `routing="osrm"` only
  when every routed option came from OSRM.
- `is_stale`: `verified_at` older than `STALENESS_DAYS` (default 14), or missing.

### 5. `POST /api/v1/shops`

Admin gate (`RequireAdmin`). Body: `name` (1–150), `ward_or_area` (optional ≤100,
nullable), `lat`, `lng`, optional `owner_id` (UUID of an existing user).

→ `201` with the shop (`id`, `name`, `ward_or_area`, `lat`, `lng`,
`distance_km: null`, `is_verified_merchant: false`). When `GEO_BACKEND=redis`,
creation writes through to the Redis GEO index (failure is logged, never fatal).

### 6. `POST /api/v1/prices/manual`

Admin gate. Body is a **JSON array** (single or batch):

```json
[{"shop_id": "uuid", "product_id": "uuid", "price_npr": 125.5,
  "source_type": "merchant_manual", "submitted_by": "uuid|null"}]
```

`price_npr > 0`; `source_type` ∈ `merchant_manual`, `merchant_voice`,
`merchant_ocr`, `crowd_receipt`, `crowd_manual`; `submitted_by` optional UUID.
→ `200 {"updated": n, "price_ids": [uuid, ...]}`.

Upsert semantics: one `shop_prices` row per `(shop_id, product_id)`; updating
changes `price_npr`, `source_type`, `submitted_by`, `confidence_score` (1.00 here)
and `verified_at` (now), while `in_stock` is only set on insert. Every entry
appends a `price_history` row. Both happen in one primary transaction.

### 7. Ingestion

- `POST /api/v1/ingest/voice` — multipart `file` + optional `shop_id` (UUID);
  MIME must be in `ALLOWED_AUDIO_TYPES`. `input_type` is implicit `voice`.
- `POST /api/v1/ingest/image` — multipart `file`, `input_type` ∈
  `receipt_photo` (default) | `shelf_photo` | `shopping_list_photo`, optional
  `shop_id`; MIME must be in `ALLOWED_IMAGE_TYPES`.
- Both → `202 {"job_id": string, "status": "pending"}`. Upload checks order:
  early `Content-Length > MAX_REQUEST_BODY_BYTES` gate (413 envelope from
  middleware, before multipart parsing or upload handlers) → form validation
  (422) → shop existence (422 when `shop_id` is unknown) → file presence (422)
  → MIME (415) → per-file size (`MAX_UPLOAD_BYTES`, 413). When
  `ALLOW_INSECURE_DEV=true`, `application/json` and `application/octet-stream`
  uploads are accepted in addition to the allowlists. Requests without
  `Content-Length` (chunked) bypass the header gate; Django's
  `DATA_UPLOAD_MAX_MEMORY_SIZE` (mapped to 413 by `handler400`) and the in-view
  size check remain the backstop (chunked multipart bodies may spool to a
  temporary file before that 413).
- Jobs are persisted in the `ingestion_jobs` table (multi-worker safe): any
  Gunicorn worker can read or confirm a job created by another. Jobs reference
  an internal demo submitter user (phone `0000000000`, role `shopper`), created
  lazily because `user_id` is NOT NULL. Processing still runs inline before the
  202 response; there is no background worker.
- The extractor accepts a JSON array of items (or `{"items": [...]}`), validates
  each strictly (`raw_name`, optional `normalized_name`/`brand`/`unit_value`/
  `unit_type`, `qty > 0` default 1, `price_npr > 0` required), ignores
  client-supplied confidence, redacts phone/PAN/card/email-like tokens in
  `raw_name`, `normalized_name` and `brand`, and resolves against the catalog
  using SHA-256 hashed embeddings (cosine ≥ 0.88 auto-matches → `confidence = 1.0`).
  Passing upload bodies stay in request memory (`FILE_UPLOAD_MAX_MEMORY_SIZE`
  equals `MAX_REQUEST_BODY_BYTES`); the app never persists raw bytes, and only
  the redacted item dicts are stored in `raw_extracted_json`. Any
  extraction/validation failure yields `status="failed"`, an `error_message`,
  and an empty item list.
- Every successful extraction ends in `status="needs_review"` — even when all
  items auto-matched (pre-resolved items have `needs_review=false` and a
  `suggested_product_id`, but prices are not written until confirmation).
- `GET /api/v1/ingest/jobs/{job_id}` → `{"job_id", "status", "input_type",
  "items": [{"raw_name", "normalized_name", "brand", "unit_value", "unit_type",
  "qty", "price_npr", "suggested_product_id", "similarity", "confidence",
  "needs_review"}], "error_message"}`; unknown/malformed job id → 404.
- `POST /api/v1/ingest/jobs/{job_id}/confirm` — admin gate; body
  `{"resolutions": [{"item_index": int ≥ 0, "canonical_product_id": "uuid"}], "shop_id": "uuid (optional)"}`.
  - **Idempotent replay**: if `committed_at` is already set the job is returned
    unchanged with zero writes (resolutions/`shop_id` in the replay request are
    ignored).
  - Otherwise the job must be `needs_review` (else 422); unknown job → 404.
  - **Shop resolution**: if the job already references a shop, payload `shop_id`
    is optional — if supplied it must match the job's shop (a different value is
    a 422 validation error, "does not match"); if omitted the job's shop is used.
    If the job has **no** `shop_id` (uploaded without one), payload `shop_id` is
    required: an unknown shop returns 422 with `details: [{"field": "shop_id",
    "reason": "shop not found"}]`; omitting it returns 422 ("job has no shop_id;
    supply shop_id in the confirm request"). On success the job row records the
    resolved `shop_id`.
  - Every item must end resolved (resolution applied or previously suggested);
    `item_index` out of range → 422; non-positive `price_npr` → 422. Every
    resolved `canonical_product_id` must reference an existing product before
    any write — unknown ids return 422 with
    `details: [{"field": "canonical_product_id", "reason": "product not found"}]`
    and write nothing.
  - **Concurrency-safe once-only commit**: the whole operation is one primary
    transaction that locks the job row (`SELECT ... FOR UPDATE`), re-reads
    `committed_at` on the locked row (returning unchanged if another transaction
    committed), and guards the final job update with `WHERE committed_at IS NULL`
    requiring exactly one updated row. A losing update re-fetches the job: if it
    is committed (another transaction won), the loser rolls back its duplicate
    prices/history/trust writes and returns the committed job (200 replay); if
    the row is uncommitted/missing, it raises and the transaction rolls back.
    Parallel confirms therefore cannot double-write history or double-bump trust.
  - Inside that transaction: upsert prices + append history + increment submitter
    `trust_score`, and mark the job `status="completed"`, `committed_at=now`,
    `completed_at=now` (with the resolved items persisted). The internal demo
    submitter (phone `0000000000`) is stored as `submitted_by=NULL` and gets no
    trust bump; any other user id is stored as `submitted_by` and bumped.
  - `source_type` by input type: `voice` → `merchant_voice`, `receipt_photo` →
    `crowd_receipt`, `shelf_photo` → `merchant_ocr`, `shopping_list_photo` →
    `crowd_manual`.
  - Retention: `manage.py purge_ingest_jobs [--older-than-days 14]
    [--needs-review-days 30]` marks stale `pending`/`processing` jobs as failed,
    deletes failed/completed jobs older than `--older-than-days`, and deletes
    `needs_review` jobs older than `--needs-review-days`; committed
    prices/history remain in `shop_prices`/`price_history`.

## Admin gate (`RequireAdmin`)

Applied to `POST /shops`, `POST /prices/manual`, and `POST /ingest/jobs/{id}/confirm`.
Reads `settings.ADMIN_TOKEN` and `X-Admin-Token` on every request:

1. `ADMIN_TOKEN` unset + `ALLOW_INSECURE_DEV=true` → allowed (local dev only).
2. `ADMIN_TOKEN` unset + dev mode off → **503 `service_unavailable`**.
3. `ADMIN_TOKEN` set → header must match with constant-time comparison
   (`secrets.compare_digest` on UTF-8 bytes) else **403 `forbidden`**.

`config.settings.production` forces `ALLOW_INSECURE_DEV=False` regardless of env
and requires `ADMIN_TOKEN` to be present, at least 16 characters, and free of
placeholder markers (`change-me`, `dev-only`, `example`, `insecure`, `todo`, …).
`config.settings.local` defaults `ALLOW_INSECURE_DEV` to `False`; dev bypass is
explicit opt-in only (and still requires `ADMIN_TOKEN` to be unset).

## Identifier contract (UUIDv7)

Every primary key is a UUID; app inserts and seed rows use `uuid-utils` v7
(`catalog.ids.new_uuid`). PostgreSQL defaults use `uuid_generate_v7()` from
`pg_uuidv7` (migration 0002 sets them on all six tables); `uuid-ossp` remains
installed. Never v4, never integer IDs.

## Database contract

Six tables with the original names and constraints: `users`, `shops`,
`canonical_products`, `shop_prices`, `price_history`, `ingestion_jobs`.

- `catalog/migrations/0001_initial.py` — portable Django schema for all six
  models, check constraints, unique `(shop_id, product_id)`, and portable
  indexes (`idx_shops_active` partial, `idx_canonical_products_name_en`,
  `idx_shop_prices_product` partial, `idx_shop_prices_shop`,
  `idx_shop_prices_verified_at`, `idx_price_history_lookup`,
  `idx_ingestion_jobs_user`). `ingestion_jobs.committed_at` (nullable) is the
  confirm-once idempotency marker; `raw_extracted_json` stores the redacted
  extracted item dicts.
- `catalog/migrations/0002_postgres_objects.py` — **PostgreSQL-only** raw SQL,
  vendor-guarded so SQLite migrations are a clean no-op:
  - extensions `postgis`, `pg_trgm`, `vector`, `uuid-ossp`, `pg_uuidv7`
    (`IF NOT EXISTS`) and `uuid_generate_v7()` defaults on all six PKs;
  - `kambhaau_alias_text(jsonb)` IMMUTABLE helper (aliases are JSONB in this
    port). Non-array JSONB (scalar/null) returns `''` via a `CASE
    jsonb_typeof(...) = 'array'` guard so the generated column/index stay safe.
    The same definition is included in `ops/postgres/init/001-extensions.sql`;
  - `shops.location GEOGRAPHY(Point,4326)` backfilled from `(lng, lat)`, kept in
    sync by the `trg_shops_location` BEFORE INSERT/UPDATE trigger, NOT NULL,
    GIST index `idx_shops_location`;
  - `canonical_products.search_tsv` STORED generated tsvector (`name_en`,
    `brand`, `category`, `name_ne`, aliases) + GIN index `idx_products_tsv`;
    trigram GIN indexes `idx_products_name_trgm`, `idx_products_name_ne_trgm`,
    `idx_products_aliases_trgm`; `idx_canonical_products_name_en`;
  - `canonical_products.search_embedding VECTOR(768)` placeholder + HNSW
    `idx_products_embedding` (`vector_cosine_ops`); pgvector has no Django-native
    field so the column is intentionally not a model field;
  - covering partial index `idx_shop_prices_shop_product`
    (`(shop_id, product_id) INCLUDE (price_npr, verified_at) WHERE in_stock = TRUE`)
    plus idempotent re-declarations of the portable indexes.

`shop_prices.source_type` and `ingestion_jobs.input_type/status` keep their check
constraints; `price_history.price_npr > 0`; `canonical_products.unit_value > 0`
and unit-type enum; `shops.lat/lng` range checks are added for the split float
columns. `aliases` is a JSONB array of strings on PostgreSQL (JSON text on
SQLite) instead of `TEXT[]`.

## Read replica contract

- Only configured when `POSTGRES_REPLICA_HOST` is set, and only honoured by
  `config.settings.production`, which installs `PrimaryReplicaRouter`.
- `db_for_write` → `default` always; `allow_migrate` → `default` only.
- `db_for_read` → `replica` for `CanonicalProduct`, `Shop`, `ShopPrice`,
  `PriceHistory`; an explicit `using` hint beats an `instance` hint (which uses
  that instance's DB); other models (e.g. `User`, `IngestionJob`,
  contenttypes) read from `default`.
- Discovery reads that fail with `OperationalError`/`InterfaceError` retry once
  on `default` and log a warning (other exceptions propagate; an error already
  on `default` is never self-retried). Writes always resolve through
  `router.db_for_write` and never touch the replica, even if a caller chained
  `.using("replica")` on a write helper; callers can force a primary read with
  `.using("default")`.
- Replication is asynchronous: search/basket reads may lag just-written prices.
