# Architecture

## Module map

| Path | Responsibility |
| --- | --- |
| `config/settings/{base,local,test,production}.py` | settings package; env-driven runtime knobs, fail-closed secrets/admin token validation (locked domain constants live in `services/optimizer.py` and `services/matcher.py`) |
| `config/routers.py` | `PrimaryReplicaRouter` — production only, installed when a `replica` alias exists |
| `config/urls.py` | `/health` + `/api/v1/` include; JSON `handler400` (413 for `RequestDataTooBig`)/`handler404`/`handler500` |
| `api/middleware.py` | `PayloadTooLargeMiddleware`: rejects unsafe requests with `Content-Length > MAX_REQUEST_BODY_BYTES` as 413 before any parser/upload handler runs |
| `catalog/models.py` | six ORM models mirroring the DDL; managers attached via `objects = ...QuerySet.as_manager()` |
| `catalog/managers.py` | custom QuerySets: all data fetching, ordering, annotations, read fallback and primary-only writes |
| `catalog/migrations/0001_initial.py` | portable schema (SQLite + PostgreSQL) |
| `catalog/migrations/0002_postgres_objects.py` | vendor-guarded raw SQL: extensions, PostGIS/VECTOR columns, generated `search_tsv`, GIN/HNSW/GIST/covering indexes |
| `catalog/seed_data.py`, `catalog/pilot_seed.json` | deterministic 150-product / 10-shop dataset, stable UUIDv7 cache |
| `catalog/management/commands/seed_staples.py` | idempotent seed command with `--dry-run` |
| `catalog/management/commands/rebuild_read_indexes.py` | rebuilds Redis GEO (when `GEO_BACKEND=redis`) and Meilisearch (when `SEARCH_BACKEND=meilisearch`) reading explicitly from the primary; run once by the container entrypoint |
| `catalog/management/commands/purge_ingest_jobs.py` | retention command: stale pending/processing → failed, deletes failed/completed older than `--older-than-days` (14) and needs_review older than `--needs-review-days` (30) |
| `services/optimizer.py` | pure landed-cost math, freshness, complete/partial ranking, best 2-stop split; routing injected |
| `services/search_service.py` | pure `normalize`, `similarity`, `product_score`, `rank_products`; `SearchResponse`/`SearchResult` output shapes |
| `services/search_cache.py` | thread-safe bounded (512, FIFO) in-process search cache, TTL from settings |
| `services/matcher.py` | SHA-256 hashed embeddings, cosine similarity, ≥ 0.88 product resolution |
| `services/privacy.py` | phone/PAN/email/card redaction (plain regex helpers; no file handling) |
| `services/osrm_client.py` | sync OSRM client with timeout + haversine × 2 × 1.35 fallback |
| `services/geo.py` | sync Redis GEO read-index client (`GEOADD`/`GEOSEARCH`/hash meta), fake-client friendly |
| `services/meili.py` | sync Meilisearch client + index settings/rebuild; lazy per-process readiness probe (`GET /indexes/{index}`, cached) |
| `services/job_store.py` | DB-backed job store over `IngestionJob`: `create_job`/`get_job`, internal demo submitter (`phone 0000000000`), redacted item JSON helpers |
| `services/ingest.py` | deterministic extraction, redaction, matching, inline `process_job(job_id, payload)`, confirm-once `confirm_job` |
| `api/serializers.py` | DRF request validators (Pydantic-equivalent rules) + response serializers |
| `api/permissions.py` | `RequireAdmin` fail-closed admin gate |
| `api/exceptions.py` | error envelope handler, 422 mapping, 404/500 handlers |
| `api/views.py`, `api/urls.py` | thin sync DRF views for `/api/v1/*` |

Dependency direction: `api` → `catalog.managers` / `catalog.models` / `services`;
`services` → Django `settings` and lazily models for evaluation; models/managers
never import `api`. Most services are pure domain or client modules; ingestion
(`services/ingest.py`, `services/job_store.py`) is orchestration that by design
uses the model managers/querysets directly for its transactional work — there is
no repository layer anywhere.

## Django way: managers/querysets own data fetching

Each model has a `models.QuerySet` subclass attached as its manager; chainable
methods return cloned querysets (SQL-side filters), terminal methods document the
Python materialisation they require.

| Model | QuerySet | Chainable | Terminal |
| --- | --- | --- | --- |
| `User` | `UserQuerySet` | `merchants()`, `shoppers()` | `bump_trust(user_id)` — `F()` update on the write alias |
| `Shop` | `ShopQuerySet` | `active()`, `verified()` | `nearby(lat, lng, radius_km)`, `register(...)`, `rebuild_geo_index()` |
| `CanonicalProduct` | `CanonicalProductQuerySet` | `by_ids(ids)` | `search_candidates(q, limit)`, `search_ranked(q, limit)` |
| `ShopPrice` | `ShopPriceQuerySet` | `available()`, `for_shops(ids)`, `for_products(ids)`, `for_basket(...)` | `lowest_per_product()`, `bulk_upsert_with_history(entries)` |
| `PriceHistory` | `PriceHistoryQuerySet` | `for_shop_product(shop_id, product_id)` | — |
| `IngestionJob` | `IngestionJobQuerySet` | `for_user(user_id)`, `by_id(job_id)` | — |

Shared helpers on `KambhaauQuerySet`:

- `execute_or_fallback()` — evaluates on the router-chosen DB; on
  `OperationalError`/`InterfaceError` logs a warning and retries once with
  `.using("default")`. Other exceptions propagate. When the alias is already
  `default` there is no fallback: the error propagates (no self-retry).
- `_write_db()` — resolves `router.db_for_write(model)` explicitly (falling back
  to `default`), so write helpers (`bulk_upsert_with_history`, `bump_trust`,
  `register`) can never resolve to a replica; a chained `.using("replica")` is
  deliberately ignored for writes, and every inner write uses that alias.

`ShopQuerySet.nearby` is terminal because distance ordering needs PostGIS on
PostgreSQL (raw cursor on `self.db`, i.e. the replica when routed, with fallback)
and haversine in Python on SQLite; it attaches `distance_km` to each returned
`Shop` (unsaved instances for the raw/Redis paths, real instances for SQLite).
`ShopQuerySet.register` creates on the primary and writes through to Redis GEO
when `GEO_BACKEND=redis`. `rebuild_geo_index()` reads active shops from the
primary (`using("default")`) and powers the read-index command.

`CanonicalProductQuerySet.search_candidates` is the DB prefilter: Meilisearch
when `SEARCH_BACKEND=meilisearch` and its lazy per-process probe reports the
index ready (errors fall through), otherwise on PostgreSQL a prefix
`to_tsquery('simple', ...)` on the generated `search_tsv` with a pg_trgm `%`
union only when prefix finds nothing, or on SQLite a scan of the ordered catalog
keeping products with `product_score(query, product) >= 0.25` (the same scoring
rule used for ranking, so typo tolerance works without trigram indexes).
`search_ranked` overfetches `limit × 3` and applies the pure scoring helpers
from `services/search_service.py` (0.25 floor, sort `(-score, name_en)`).

`ShopPriceQuerySet.bulk_upsert_with_history(entries)` accepts plain dicts
(`shop_id`, `product_id`, `price_npr`, `source_type`, optional `submitted_by`,
`confidence_score`), runs `update_or_create` per entry plus a `PriceHistory`
`bulk_create` inside `transaction.atomic(using=<write db>)`, and returns price
IDs. `confirm_job` wraps this plus `User.objects.bump_trust` plus the job's
`committed_at`/`status` update in one transaction so prices, history, trust and
the idempotency marker move together.

Ingestion jobs are database rows (`IngestionJob`), not in-process state, so any
Gunicorn worker can read/confirm a job created by another. Extraction still runs
inline on the request's upload bytes: `PayloadTooLargeMiddleware` rejects bodies
whose `Content-Length` exceeds `MAX_REQUEST_BODY_BYTES` with 413 before parsing,
`FILE_UPLOAD_MAX_MEMORY_SIZE` equals that cap so passing bodies stay in memory,
and the app never persists raw bytes (only redacted item dicts go into
`raw_extracted_json`). Requests without `Content-Length` (chunked) cannot be
gated from headers; Django's `DATA_UPLOAD_MAX_MEMORY_SIZE` (413 via `handler400`)
and the in-view `MAX_UPLOAD_BYTES` check remain the backstop and a large chunked
multipart upload may spool briefly to a temporary file before that 413. Every
non-failed extraction ends in `needs_review` (auto-matched items are pre-resolved
but uncommitted); `confirm_job` locks the job row inside its transaction and is
the only place prices are written.

`confirm_job` validates that every resolved `canonical_product_id` exists before
writing anything (unknown → 422 field detail); its final guarded update must
touch exactly one row. If a concurrent transaction committed first, the losing
attempt rolls back its duplicate writes and returns the committed job (replay);
if the row is uncommitted/missing it raises and rolls back.

Pure domain code stays outside managers: `services/optimizer.py` receives
evaluated `Shop`/`CanonicalProduct`/`ShopPrice` instances (duck-typed attributes)
and an injected routing callable; `product_score`/`rank_products` operate on
model instances. Ingestion orchestration (`services/ingest.py`,
`services/job_store.py`) is the deliberate exception: it composes model
managers/querysets (`IngestionJob`, `ShopPrice.bulk_upsert_with_history`,
`User.bump_trust`) inside its transaction rather than hiding them behind another
abstraction layer — data access stays in the custom QuerySets.

## Request flow

```
DRF view (api/views.py)
  -> serializer validates request (422 on failure)
  -> managers: Model.objects.<chain> or Model.objects.<terminal>()
       -> router chooses alias (prod: replica for read models) + fallback to default on connection error
  -> pure service (optimizer / search scoring / ingest / matcher)
  -> response serializer -> JSON
```

Writes go through manager terminal methods or `ShopPrice.objects.bulk_upsert_with_history`,
always on the primary; migrations only ever touch `default`.

## Read replica topology

```mermaid
graph LR
    W[DRF views / writes<br/>POST prices, confirm, shops] -->|db_for_write = default| P[(postgres-primary<br/>PostgreSQL 16 + PostGIS/pgvector)]
    R[Discovery reads<br/>search · nearby · basket<br/>CanonicalProduct/Shop/ShopPrice/PriceHistory] -->|db_for_read = replica| S[(postgres-replica<br/>physical standby)]
    P -.->|WAL streaming, async| S
    R -.->|OperationalError/InterfaceError:<br/>retry once on default| P
    M[migrations · seed_staples · rebuild_read_indexes] --> P
```

Same-server demo (Compose profile `replica`): standby initialised once with
`pg_basebackup -h postgres-primary -U replicator -D $PGDATA -Fp -Xs -P -R`,
credentials supplied via `PGPASSFILE`; the primary init script creates the
replication role and adds `host replication <user> all scram-sha-256` to
`pg_hba.conf`; `wal_level=replica`, `max_wal_senders=5`, `max_replication_slots=5`,
`hot_standby=on`. Extensions and schema replicate physically (base backup), so
migrations never run on the standby.

Replication is **asynchronous**: neither `synchronous_commit` nor
`synchronous_standby_names` is set on the primary (defaults:
`synchronous_commit=on`, empty `synchronous_standby_names`), so commits never
wait on the standby and writes cannot stall if the standby is slow or down. The
trade-off is replication lag: discovery reads may briefly miss a just-written
price (use `.using("default")` for read-after-write). To require synchronous
standby acknowledgement instead, set `synchronous_standby_names = '*'` (or a
named standby) and `synchronous_commit = 'on'`/`'remote_apply'` on the primary —
at the cost of blocking/failing writes whenever no synchronous standby is
connected. No physical replication slot is created (the standby streams via its
`primary_conninfo`), so WAL is not retained for an offline standby: if required
segments are recycled during a long outage, rebuild the standby from a fresh
`pg_basebackup`.

Production can be a separate or managed PostgreSQL standby: only
`POSTGRES_REPLICA_HOST/PORT/DB/USER/PASSWORD` change; code is identical.
Limitations: colocated standby is not HA and not a backup; replication is
asynchronous, so reads can lag just-written prices (acceptable for discovery;
`using("default")` is available for read-after-write). PgBouncer pooling and
Patroni-style auto-failover are future work and out of scope.

Fallback is deliberately narrow: `execute_or_fallback()` and the raw/Redis read
paths catch only `OperationalError`/`InterfaceError` (logged at WARNING) and
retry on the primary; errors already on the primary alias, and programming
errors, propagate. SQLite tests exercise this with stub querysets and with a
router + unreachable replica path. Real-PostgreSQL integration tests
(`tests/integration/`, opt-in via `POSTGRES_HOST`/`INTEGRATION_DB=1` plus
`config.settings.integration`) cover the PostgreSQL-only SQL and, when
`POSTGRES_REPLICA_HOST` is set, streaming replication, replica-routed reads and
primary-only writes; they auto-skip in the default `pytest` run.

## Optimizations ported (with measured results from the original 20k-item benchmark)

The parent project benchmarked 20,000 products / 30 shops / 600,000 prices on an
8 vCPU VPS with Compose, Postgres 16, and k6. Changes ported here:

| Change | Measured before → after |
| --- | --- |
| Search: `to_tsquery('simple', safe_tokens)` prefix lookup on generated `search_tsv`, pg_trgm `%` fallback only on miss; `pg_trgm.similarity_threshold=0.25` set at connection startup | ~161 ms seq scan → ~32 ms bitmap index scan for the trigram branch |
| Added `idx_products_name_ne_trgm`, `idx_canonical_products_name_en`, `idx_products_aliases_trgm` | name_ne had no index; `ORDER BY name_en` uses index scan |
| Connection pool `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5` per worker; Django `CONN_HEALTH_CHECKS` / `CONN_MAX_AGE` health checks | max 31 connections, no pool timeouts under sweep, no leaked transactions |
| Scoped `active_prices` by candidate shops/product ids + covering partial index `idx_shop_prices_shop_product` | 118 ms / 600k rows → ~22 ms / 20k rows |
| Price lookup deferred until final search hits are known | search with coords no longer enriches dropped candidates |
| Bounded 15 s in-process search cache (512 entries) | repeated query 61 RPS p95 2.17 s → 928 RPS p95 4.7 ms; unique coords 148 RPS p95 865 ms; mixed ramp 93 → 167 RPS |
| Haversine default router (no external OSRM in the hot path), bounded routing fan-out | zero external calls; OSRM opt-in with fallback |
| 4 Gunicorn workers (was 1) | mixed 64 → 93 RPS p95 1.04 s → 714 ms; 50 VUs 64 → 96 RPS; 8 workers made nearby worse (565 → 393 RPS) |
| Capacity after search work | ~150–200 concurrent users within 1 s p95; ~350 RPS saturation |

Optional backends — why defaults stay on PostgreSQL:

- **Redis GEO** (`GEO_BACKEND=redis`): the isolated `GEOSEARCH` microbenchmark is
  ~2,000 ops/s, but end-to-end A/B at 30 shops was **slower** than PostGIS
  (`/shops/nearby` 565 → 473 RPS, p95 206 → 254 ms; search with coords 160 →
  125 RPS) because the Redis path adds a second round trip plus metadata fetches.
  Kept opt-in for catalogs with thousands of shops; any failure falls back to PostGIS.
- **Meilisearch** (`SEARCH_BACKEND=meilisearch`, cache disabled): modest **13–17%**
  gain (no-coords 224 → 254 RPS p95 499 → 419 ms; with coords 134 → 150 RPS;
  mixed 171 → 200 RPS), 0 errors, but adds a stateful service to operate. Default
  stays Postgres; Meili sync runs once per container start, never per worker, and
  each worker probes index readiness lazily (`GET /indexes/canonical_products`,
  cached briefly) instead of trusting another process's state flag.
- Remaining bottleneck in the original measurements was Postgres search CPU and
  the extra nearby/price queries per request, not the framework. Future options
  listed there (precomputed lowest-price table, numeric lat/lng bounding box,
  capping split pairs to nearest 12) are not implemented.

## Deviations from the original backend and why

| Original | This port | Reason |
| --- | --- | --- |
| SQLAlchemy async data-access classes | Django ORM + sync custom QuerySets/Managers | Django house style; ORM is sync and Gunicorn sync workers match |
| `aliases TEXT[]`, `kambhaau_alias_text(TEXT[])` | `JSONField` (JSONB) aliases; `kambhaau_alias_text(jsonb)` | portability to SQLite tests; INDEX on `kambhaau_alias_text(aliases) gin_trgm_ops` preserved |
| `shops.location GEOGRAPHY` only | `lat`/`lng` float columns + Postgres-only `location` synced by trigger | SQLite tests and seed/register portability; trigger keeps PostGIS query fast |
| `search_tsv` computed column + `search_embedding vector(768)` modeled in SQLAlchemy | Portable Django fields in 0001; Postgres-only columns/indexes added by vendor-guarded 0002 | Django has no native tsvector/pgvector field; SQLite tests must migrate |
| Async FastAPI + Pydantic + Celery placeholder | Sync DRF + serializers; jobs persisted in `ingestion_jobs` and processed inline | database-backed jobs are visible to every worker without a separate queue |
| In-memory job dict + temp upload file | `IngestionJob` rows + request bytes in memory (Content-Length 413 gate before parsing) | jobs must survive across Gunicorn workers and restarts; raw bytes never persisted by the app |
| Auto-matched jobs completed immediately (no prices written) | extraction always leaves `needs_review`; `committed_at` marks the one-time confirm commit | fixes the upstream bug while keeping confirm replay idempotent |
| Pydantic validation returns 422 | DRF validation returns 400 → handler remaps to 422; malformed JSON → 422 `validation_failed` | preserve the contract |
| `require_admin` dependency reads settings per call | `RequireAdmin` permission reads `django.conf.settings` per call | same fail-closed semantics (503 unset/non-dev, 403 mismatch, dev bypass only when unset+dev) |
| `shop_price` upsert left `in_stock` unchanged on conflict | preserved | parity with upstream upsert |
| `min_nearby_price` lookup inside `search_service` | done in `SearchView` using `ShopPriceQuerySet.lowest_per_product()` on final page | keeps scoring pure and price shaping in querysets |
| Storage: `created_at TIMESTAMPTZ DEFAULT NOW()` | Django `auto_now_add` (and explicit defaults for `verified_at`/`recorded_at`) | ORM idiom |
| Locked constants in settings module | `services/optimizer.py` (travel rates/cap) and `services/matcher.py` (threshold/dim) | single source next to the domain code; no duplicate settings copies |
| In-process Meili `ready` flag set by the entrypoint process | lazy per-process `is_ready()` probe with short cache | entrypoint and Gunicorn workers are different processes |
| Search/nearby classes in `app/db` | `catalog/managers.py` | all data access beside models |

## Testing strategy

- `pytest-django` with `config.settings.test`: SQLite in-memory, real rows created
  by factories in `tests/conftest.py`, DRF `APIClient` for HTTP contract tests.
- Pure domain tests (`test_optimizer.py`, scoring in `test_services.py`) use
  unsaved model instances and need no database.
- Manager tests (`test_managers.py`) cover chaining, ordering, annotations,
  `bulk_upsert_with_history` update-in-place/history/atomicity, Redis/Meili
  branches with fakes, and replica fallback (stub queryset + router with an
  unreachable replica path).
- `test_geo.py` / `test_meili.py` use in-memory fake clients; `test_ingest.py`
  covers upload guards, redaction, DB persistence/fresh-worker reads, fail-closed
  confirm guards (including missing `shop_id`), trust bump, atomicity,
  commit-once/idempotent replay (incl. auto-matched jobs); `test_settings.py`
  subprocess-checks the settings split, placeholder-secret rejection and
  production fail-fast; `test_routers.py` unit-tests the router hint precedence.
- `tests/integration/` (`@pytest.mark.integration`) covers real PostgreSQL:
  schema objects (extensions, generated `search_tsv`, `kambhaau_alias_text`
  scalar/NULL safety, GIN/trgm/HNSW/GIST indexes, location trigger), prefix +
  trigram search, PostGIS nearby, basket optimize, `seed_staples` real run
  counts (`test_postgres.py`, primary-only via an autouse fixture clearing
  `DATABASE_ROUTERS`), and — marked `@pytest.mark.replica` in `test_replica.py`
  with `POSTGRES_REPLICA_HOST` set — `pg_stat_replication` streaming plus
  router-selected replica reads vs primary writes. Without
  `POSTGRES_HOST`/`INTEGRATION_DB=1` and `config.settings.integration` they are
  auto-skipped with a clear reason, so no network, Postgres, Redis, OSRM, or AI
  keys are required for the default `pytest` run. README documents how to run
  the primary-only (`-m "integration and not replica"`) and replica (`-m replica`)
  suites against the Compose stack; they are not run by CI.
- Runtime dependencies (`requirements.txt`) are separated from test tooling
  (`requirements-dev.txt`, includes `-r requirements.txt`); the container image
  installs runtime only and CI installs dev.
