# KamBhaau — API contract (Django + DRF port)

This is the Django/DRF restatement of the original KamBhaau backend contract.
Endpoint payloads, status codes, validation rules, constants and error
`code`/`message`/`details` are preserved. Two contract-level additions in 0.x:

- **Every `/api/v1/*` response uses one envelope** — `{"success", "data",
  "error", "meta"}` — for success and every error family (breaking shape change
  from the earlier flat bodies). `/health` stays plain.
- **Important writes accept an optional `Idempotency-Key` header** for safe
  retries; ingestion uploads are processed asynchronously by an outbox + Celery
  worker.

## Response envelope

Success:

```json
{"success": true, "data": {"query": "chaamal", "results": []}, "error": null, "meta": {}}
```

Error:

```json
{"success": false, "data": null,
 "error": {"code": "validation_failed", "message": "Request validation failed",
           "details": [{"field": "q", "reason": "This field is required."}]},
 "meta": {}}
```

- All four top-level keys are always present, in that order for freshly
  generated responses: `success` (bool), `data` (endpoint payload on success,
  `null` on error), `error` (`null` on success, `{code, message, details}` on
  error), `meta` (always an object, `{}` today; reserved for pagination/request
  metadata). JSON object order is not semantically significant; idempotent
  replays reconstruct the top-level order.
- Endpoint-specific payloads move **unchanged** under `data` (see each endpoint
  below). HTTP status codes are unchanged.
- Errors from every path use the same envelope: DRF exception handler (400/401/
  403/404/405/409/413/415/422/503), `PayloadTooLargeMiddleware` 413, Django
  `handler400`, validation, idempotency conflicts, method errors and 404/500.
- **Exception:** `GET /health` and `GET /api/v1/health` stay plain
  `{"status": "ok"}` (probe endpoints, not part of the API envelope).
- `Idempotency-Key` stores and replays the **full envelope**; a replay returns
  the stored status and envelope body plus `Idempotency-Replayed: true`.

## Runtime and ports

| Service | Port | Notes |
| --- | --- | --- |
| Django web (`web`) | 8000 (`/health`, `/api/v1/*`) | Gunicorn `config.wsgi:application`, production settings |
| Celery worker (`worker`) | none (queue consumer) | queues `ingest`, `indexing`, `maintenance`; no published port |
| Celery beat (`beat`) | none | daily/hourly maintenance schedule (UTC) |
| Outbox relay (`relay`) | none | `manage.py publish_outbox --loop`; publishes committed outbox rows to Celery |
| PostgreSQL primary (`postgres-primary`) | 5432 (Compose maps `127.0.0.1:5432`) | `postgis`, `pg_trgm`, `vector`, `uuid-ossp`, `pg_uuidv7` |
| PostgreSQL replica (`postgres-replica`, profile `replica`) | 5432 (Compose maps `127.0.0.1:5433`) | streaming standby; optional |
| Redis (`redis`) | 6379 (Compose maps `127.0.0.1:6379`) | Celery broker DB 1 by default; optional Redis GEO read index on DB 0 |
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
- Error bodies put `{code, message, details}` under `error` in the envelope
  above (the old flat `{"error": ...}` body is gone in 0.x):

```json
{"success": false, "data": null,
 "error": {"code": "validation_failed", "message": "Request validation failed",
           "details": [{"field": "q", "reason": "This field is required."}]},
 "meta": {}}
```

| Status | `error.code` | When |
| --- | --- | --- |
| 401 | `unauthorized` | reserved |
| 403 | `forbidden` | admin token missing/wrong when a token is configured |
| 404 | `not_found` | unknown route, unknown job |
| 405 | `method_not_allowed` | wrong HTTP method |
| 409 | `conflict` | generic reserved conflict |
| 409 | `idempotency_conflict` | `Idempotency-Key` reused with a different request fingerprint (different body/path/operation) |
| 409 | `idempotency_in_progress` | `Idempotency-Key` has a fresh `in_progress` lease (another request is still executing) |
| 413 | `payload_too_large` | `Content-Length` exceeds `MAX_REQUEST_BODY_BYTES` (rejected before parsing by `PayloadTooLargeMiddleware`), upload exceeds `MAX_UPLOAD_BYTES` (in-view), or a body without `Content-Length` exceeds Django's `DATA_UPLOAD_MAX_MEMORY_SIZE` (`handler400`) |
| 415 | `unsupported_media_type` | upload MIME not allowed, or unsupported request content type |
| 422 | `validation_failed` | DRF validation error, malformed JSON, invalid `Idempotency-Key`, confirm state errors, lat/lng mismatch, unknown FK references (pre-validated with field details or a generic `IntegrityError` message) |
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
`Content-Type, X-Admin-Token, Idempotency-Key`; exposed headers
`Idempotency-Replayed` (`CORS_EXPOSE_HEADERS` so browser JS can read the replay
marker); credentials disabled.

## Idempotency (`Idempotency-Key`)

Stripe-style optional header on important write operations so clients can retry
safely after timeouts/network errors. Without the header, behaviour is exactly
as documented; every other endpoint (read-only search/nearby/basket, multipart
uploads) ignores it and is not wrapped.

| Endpoint | Scope (`idempotency_records.scope`) |
| --- | --- |
| `POST /api/v1/prices/manual` | `prices.manual` |
| `POST /api/v1/shops` | `shops.create` |
| `POST /api/v1/ingest/jobs/{job_id}/confirm` | `ingest.confirm` |

Header rules: honoured only on `POST` (other methods follow the normal DRF
route, so e.g. `PUT` with an invalid body and a key returns `405`, not `422`).
Optional; when present it must be 1–255 characters from
`[A-Za-z0-9._:-]`. Missing header → normal path. Present but empty/invalid →
`422 validation_failed` with `details: [{"field": "Idempotency-Key", "reason":
"..."}]`, no business writes and no record. The key is a client-chosen retry
token, not a secret or credential.

Behaviour:

1. Auth/permissions run first (`RequireAdmin` on all three): 403/503 responses
   never create a record. Body validation also runs before claiming, so a 422
   validation error creates no record and the same key can be retried with the
   corrected payload.
2. Fingerprint = SHA-256 over canonical JSON of `{method, scope, path,
   body}`, where `body` is the serializer-validated request body. Scope is the
   operation name, not the raw URL, so the same key can be reused independently
   on different operations. `path` is included so the same key on two different
   confirm jobs (`/ingest/jobs/{job_id}/confirm`) conflicts rather than replaying
   another job's response.
3. In **one transaction** on the primary: claim `(scope, key)`; run the handler;
   store the 2xx response status/body; mark the record `completed` (the update
   must match exactly one in-progress row, otherwise the transaction is rolled
   back); commit. If the handler raises (validation/not-found/etc.) or returns a
   non-2xx status, the transaction rolls back including the idempotency row, so
   the key is retryable. Only 2xx responses are stored/replayed. Handler-queued
   eager outbox dispatch (e.g. Redis GEO sync from `Shop.register`) is deferred
   until this outer transaction commits and is discarded on rollback, so a
   rolled-back request never touches Redis/broker.
4. **Replay**: same key + same fingerprint on a `completed` row returns the
   stored HTTP status and the full stored envelope body with header
   `Idempotency-Replayed: true` (readable cross-origin via `CORS_EXPOSE_HEADERS`)
   and without running the handler again (no extra
   `price_history` rows, trust bumps, shops or outbox events). The internal
   `committed_at` replay of confirm still applies underneath.
5. **Conflict**: same key + different fingerprint (any scope) → `409` envelope
   `error.code="idempotency_conflict"`, message "Idempotency-Key was reused with
   a different request payload", `details: []`; original record untouched, no
   writes.
6. **In progress**: another request holds a fresh `in_progress` row for the
   same key+fingerprint (newer than `IDEMPOTENCY_LOCK_TIMEOUT_SECONDS`, default
   60) → `409` `idempotency_in_progress` ("A request with this
   Idempotency-Key is still in progress"), `details: []`. Once the lease is
   older than the timeout, the same key+fingerprint may take over the stale
   row and execute; a different fingerprint is still a conflict.
7. **TTL / cleanup**: records carry `expires_at = now +
   IDEMPOTENCY_TTL_HOURS` (default 24). Records past `expires_at` are treated as
   absent on claim (a new request may replace the row) and are deleted by
   `purge_idempotency_task` (Celery beat hourly at :30, queue `maintenance`).
   Replays work for the TTL as long as the row exists.
8. **Concurrent duplicates**: the unique `(scope, key)` constraint serialises
   concurrent claims; on PostgreSQL the losing insert waits for the winner's
   transaction and then sees the committed row (replay/conflict/in-progress); a
   unique-conflict insert uses a nested savepoint so the outer transaction stays
   usable.

Example (same key + same JSON body is a retry; changing the body is a
conflict):

```sh
curl -X POST http://127.0.0.1:8000/api/v1/prices/manual \
  -H 'Content-Type: application/json' -H 'X-Admin-Token: <token>' \
  -H 'Idempotency-Key: prices-import-2026-12-25-a' \
  -d '[{"shop_id":"<shop-uuid>","product_id":"<product-uuid>","price_npr":125.5,"source_type":"merchant_manual"}]'
# 200 {"success": true, "data": {"updated": 1, "price_ids": ["<uuid>"]}, "error": null, "meta": {}}
# retry the exact same request (e.g. after a timeout): same status/body + Idempotency-Replayed: true
# same key with a different price: 409 {"success": false, "data": null,
#   "error": {"code": "idempotency_conflict", "message": "Idempotency-Key was reused with a different request payload", "details": []}, "meta": {}}
```

Scope is deliberately coarse and reusable for future important transactions:
an order-create or stock-adjustment endpoint would pick its own scope (e.g.
`orders.create`, `stock.adjust`) and reuse the same `IdempotencyRecord` +
mixin primitive. **No order, stock or payment-gateway integration exists in
KamBhaau today** — this is the generic retry-safety layer, not payment capture
or a ledger.

## Endpoints

### 1. `GET /health` and `GET /api/v1/health`

→ `200 {"status": "ok"}` — **plain, not wrapped** in the API envelope (probe
endpoint). No auth, no database access.

### 2. `GET /api/v1/search`

Query parameters:

| Param | Rules |
| --- | --- |
| `q` | required, 1–120 chars |
| `lat` | optional, −90..90; must be supplied together with `lng` (else 422) |
| `lng` | optional, −180..180 |
| `radius_km` | optional, `0 < radius_km <= 10`; defaults to `DEFAULT_RADIUS_KM` (3.0) when coordinates are supplied |
| `limit` | optional integer 1–20 (default 20) |

→ envelope `data`: `{"query": string, "results": [{"id", "name_en", "name_ne", "brand", "category", "unit_value", "unit_type", "score", "min_nearby_price_npr"}]}`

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

→ envelope `data`: `{"shops": [{"id", "name", "ward_or_area", "lat", "lng", "distance_km", "is_verified_merchant"}]}`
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

→ `200` envelope with `data`:

```json
{
  "success": true,
  "data": {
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
  },
  "error": null,
  "meta": {}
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

Optional `Idempotency-Key` (scope `shops.create`; see Idempotency above).

→ `201` envelope with `data` = the shop (`id`, `name`, `ward_or_area`, `lat`, `lng`,
`distance_km: null`, `is_verified_merchant: false`). Shop creation and a
`shop.registered` outbox event commit in one transaction. When
`GEO_BACKEND=redis`, the `sync_shop_geo` worker adds the shop to the Redis GEO
index asynchronously (failure is logged, never fatal; the PostgreSQL read path
is authoritative). In local/test eager mode the relay runs inline right after
the transaction.

### 6. `POST /api/v1/prices/manual`

Admin gate. Body is a **JSON array** (single or batch):

```json
[{"shop_id": "uuid", "product_id": "uuid", "price_npr": 125.5,
  "source_type": "merchant_manual", "submitted_by": "uuid|null"}]
```

`price_npr > 0`; `source_type` ∈ `merchant_manual`, `merchant_voice`,
`merchant_ocr`, `crowd_receipt`, `crowd_manual`; `submitted_by` optional UUID.
Optional `Idempotency-Key` (scope `prices.manual`; see Idempotency above).

→ `200` envelope with `data`: `{"updated": n, "price_ids": [uuid, ...]}`.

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
- Both → `202` envelope with `data`: `{"job_id": string, "status": "pending"}`. Upload checks order:
  early `Content-Length > MAX_REQUEST_BODY_BYTES` gate (413 envelope from
  middleware, before multipart parsing or upload handlers) → form validation
  (422) → shop existence (422 when `shop_id` is unknown) → file presence (422)
  → MIME (415) → per-file size (`MAX_UPLOAD_BYTES`, 413). When
  `ALLOW_INSECURE_DEV=true`, `application/json` and `application/octet-stream`
  uploads are accepted in addition to the allowlists. Requests without
  `Content-Length` (chunked) bypass the header gate. Django 5.2 handles them as
  follows: chunked JSON/form bodies above `DATA_UPLOAD_MAX_MEMORY_SIZE` raise
  `RequestDataTooBig` → 413 envelope (`handler400`); a chunked **multipart**
  request with no `Content-Length` parses with empty `POST`/`FILES` (no 413 and
  no spool), so the ingest view returns its normal 422 `validation_failed`
  missing-file error. The in-view `MAX_UPLOAD_BYTES` check applies only to files
  that were accepted into `request.FILES`.
- **Asynchronous processing (outbox + Celery).** Jobs are persisted in the
  `ingestion_jobs` table (multi-worker safe): any Gunicorn worker can read or
  confirm a job created by another. Jobs reference an internal demo submitter
  user (phone `0000000000`, role `shopper`), created lazily because `user_id` is
  NOT NULL.
  - The request decodes the in-memory upload with the deterministic extractor,
    keeps only known flat scalar keys (nested lists/dicts and unknown client keys
    are dropped), pre-redacts string values, and stages the redacted candidate
    dicts on the pending job (`pending_input_json`, never returned by the API).
    Non-finite JSON numbers (`NaN`, `Infinity`, `-Infinity`, which Python's JSON
    parser accepts) are replaced by the JSON-safe string sentinel `"NaN"` before
    storage; the request still returns 202 pending and the worker rejects the
    candidate as a non-finite number (job `failed`, `extraction failed:
    ValueError`), so no non-finite value or invalid JSON is ever persisted. Raw
    upload bytes are never persisted or written to disk by the app.
  - In one database transaction it inserts the `pending` job and an
    `outbox_events` row (`event_type="ingestion.requested"`,
    `aggregate_type="ingestion_job"`, `aggregate_id=job_id`,
    `payload={"job_id": "<uuid>"}`, `dedupe_key="ingestion.requested:<job_id>"`)
    and returns `202` with `data: {"job_id", "status": "pending"}`. Matching is
    never done inline in the request.
  - The outbox relay claims due rows and dispatches
    `services.tasks.process_ingestion(job_id)` to the `ingest` Celery queue
    (Redis DB 1 broker by default; RabbitMQ via `CELERY_BROKER_URL`). The worker
    validates each candidate strictly (`raw_name` required; optional
    `normalized_name`/`brand`/`unit_value`/`unit_type`; `qty > 0` default 1;
    `price_npr > 0` required; finite numbers), ignores client-supplied
    confidence, redacts again (phone/PAN/card/email-like → markers) in
    `raw_name`, `normalized_name`, `brand`, and resolves against up to 500
    catalog products via SHA-256 hashed embeddings (cosine ≥ 0.88 auto-match →
    `confidence = 1.0`). Success stores redacted items in `raw_extracted_json`,
    clears `pending_input_json`, sets `status="needs_review"`; invalid input or
    empty candidates sets `status="failed"`, an `error_message`
    (`extraction produced no line items` or `extraction failed: ValueError`)
    and `items: []`. Transient worker errors retry up to 3 times with
    exponential backoff, then set `status="failed"`,
    `error_message="processing failed: <ExceptionType>"`.
  - Idempotency: a job is only processed while `pending`/`processing`; a
    terminal job (`needs_review`/`completed`/`failed`) is a no-op on duplicate
    delivery. A `processing` job left by a crashed worker is re-runnable on
    redelivery (deterministic output). A `processing` job older than
    `INGEST_STUCK_MINUTES` (default 15) is marked failed by the retention task.
  - **Local/test eager mode:** `CELERY_TASK_ALWAYS_EAGER=true` (default in
    `config.settings.local` and `test`) runs one relay pass inline immediately
    after the transaction commits, so uploads reach `needs_review`/`failed`
    before the 202 response returns and no Redis/worker is required. An
    exception in that eager relay pass (e.g. secondary DB failure) is logged and
    the committed job + outbox row remain intact/pending; the request still
    returns 202. Production forces `CELERY_TASK_ALWAYS_EAGER=false` (ignoring
    env), so rows wait for the `relay` service and a `worker`.
- The extractor accepts a JSON array of items (or `{"items": [...]}`). Passing
  upload bodies stay in request memory (`FILE_UPLOAD_MAX_MEMORY_SIZE` equals
  `MAX_REQUEST_BODY_BYTES`); the app never persists raw bytes. Only the redacted
  final item dicts are stored in `raw_extracted_json`; the transient staged
  candidates in `pending_input_json` are redacted before storage, never exposed
  by the API and cleared when the job completes or fails.
- `GET /api/v1/ingest/jobs/{job_id}` → envelope with `data`: `{"job_id",
  "status", "input_type", "items": [{"raw_name", "normalized_name", "brand",
  "unit_value", "unit_type", "qty", "price_npr", "suggested_product_id",
  "similarity", "confidence", "needs_review"}], "error_message"}`;
  unknown/malformed job id → 404. While `status="pending"` (or `processing`),
  `items` is `[]`; poll until `needs_review` or `failed`.
- Every successful extraction ends in `status="needs_review"` — even when all
  items auto-matched (pre-resolved items have `needs_review=false` and a
  `suggested_product_id`, but prices are not written until confirmation).
- `POST /api/v1/ingest/jobs/{job_id}/confirm` — admin gate; optional
  `Idempotency-Key` (scope `ingest.confirm`; see Idempotency above); body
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
    [--needs-review-days 30] [--stuck-minutes 15]` marks `pending` jobs older
    than `--older-than-days` failed, marks `processing` jobs older than
    `--stuck-minutes` (default `INGEST_STUCK_MINUTES=15`; or `--older-than-days`
    if sooner) failed, deletes failed/completed jobs older than
    `--older-than-days`, and deletes `needs_review` jobs older than
    `--needs-review-days`; committed prices/history remain in
    `shop_prices`/`price_history`. The same logic runs as Celery beat task
    `purge_ingest_jobs_task` daily at 03:00 UTC. Outbox retention
    (`OUTBOX_RETENTION_DAYS=7` published rows by `published_at`,
    `OUTBOX_FAILED_RETENTION_DAYS=30` dead-lettered rows by `failed_at`; pending
    and retrying rows are never purged) and idempotency retention
    (`IDEMPOTENCY_TTL_HOURS=24`) are separate beat tasks; pending outbox rows
    are never purged.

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

Every primary key is a UUID; all app inserts (including `outbox_events` and
`idempotency_records`) use `uuid-utils` v7 (`catalog.ids.new_uuid`).
PostgreSQL defaults use `uuid_generate_v7()` from `pg_uuidv7`; migration 0002
sets them on the six original tables (`outbox_events` and `idempotency_records`
are always inserted by Django with `new_uuid`, so they need no DB-side default);
`uuid-ossp` remains installed. Never v4, never integer IDs.

## Database contract

Original six domain tables with the original names and constraints: `users`,
`shops`, `canonical_products`, `shop_prices`, `price_history`, `ingestion_jobs`;
plus `outbox_events` (transactional outbox) and `idempotency_records`
(`Idempotency-Key` replay).

- `catalog/migrations/0001_initial.py` — portable Django schema for all six
  models, check constraints, unique `(shop_id, product_id)`, and portable
  indexes (`idx_shops_active` partial, `idx_canonical_products_name_en`,
  `idx_shop_prices_product` partial, `idx_shop_prices_shop`,
  `idx_shop_prices_verified_at`, `idx_price_history_lookup`,
  `idx_ingestion_jobs_user`). `ingestion_jobs.committed_at` (nullable) is the
  confirm-once idempotency marker; `raw_extracted_json` stores the redacted
  extracted item dicts.
- `catalog/migrations/0003_ingestionjob_pending_input_json.py` — adds nullable
  `ingestion_jobs.pending_input_json`: transient redacted, unvalidated candidate
  dicts staged by the request for the worker; never exposed by the API and
  cleared when the worker completes/fails the job.
- `outbox/migrations/0001_initial.py` — portable `outbox_events` table:
  `id` UUIDv7 PK, `event_type` (indexed), `aggregate_type`, `aggregate_id`,
  `payload` JSON, nullable unique `dedupe_key`, `created_at`, `available_at`,
  nullable `published_at`/`failed_at`/`claimed_at`, `attempts` (>= 0 check),
  `last_error`. Partial index `idx_outbox_pending_due` on
  `(available_at, created_at) WHERE published_at IS NULL AND failed_at IS NULL`
  for relay claims; `idx_outbox_created_at` for row age/audit (retention filters terminal timestamps). Pending
  events are written in the same transaction as the domain change; claim/
  retry/dead-letter state lives in the row.
- `idempotency/migrations/0001_initial.py` — portable `idempotency_records`
  table: `id` UUIDv7 PK, `scope` (operation name, <=80), `key` (<=255),
  `request_hash` (64 hex chars), `status` (`in_progress`/`completed` check),
  nullable `response_status`/`response_body`, `created_at`, `updated_at`,
  `expires_at`; unique `(scope, key)` (`uq_idempotency_scope_key`), non-empty
  scope/key checks, and `idx_idempotency_expires_at` for cleanup. Response
  bodies store the full API envelope; no credentials/secrets are stored.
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
- `outbox_events`, `idempotency_records` and `ingestion_jobs` always read/write
  the primary; the relay, Celery workers and beat tasks use primary writes (and
  primary reads where correctness matters).
