# Architecture

> Portfolio architecture guide for **KamBhaau**, a Django 5.2 + Django REST Framework backend for hyper-local grocery price discovery in Nepal. See [`api-contract.md`](api-contract.md) for API shapes, [`deployment.md`](deployment.md) for the runbook, and [`performance.md`](performance.md) for measured results. Every claim here matches the code in this repository.

## 1. Executive summary and goals

KamBhaau answers one question for a Lalitpur shopper: **which nearby shop gives the lowest total grocery cost once travel is included?** It is price discovery only — no checkout, payments, POS, or tax invoicing.

```
total_landed_cost_npr = round(item_subtotal + travel_cost, 2)
item_subtotal         = round(Σ(unit_price_npr × qty), 2)
travel_cost           = round(round_trip_km × rate_per_km, 2)   # public transport: Rs 20 flat round trip
```

Default routing is zero-dependency: Haversine × 2 (round trip) × 1.35 road-tortuosity factor. Walking candidates cap at 1.5 km; prices older than 14 days (`STALENESS_DAYS`) carry `is_stale=true`.

- **Bilingual autocomplete** for English, Nepali (Devanagari) and romanized aliases (`chaamal`, `chamal`, `चामल`, `jeera masino`).
- **Nearby discovery** with PostGIS `GEOGRAPHY(Point,4326)` + GIST; optional Redis GEO read index.
- **Basket optimizer**: ranked complete single-shop options, up to five partial options, and a best two-stop split with savings arithmetic.
- **Privacy-first ingestion**: deterministic extractor, PII redaction, raw bytes held only in request memory, staged redacted candidates processed by a Celery worker, once-only confirm.
- **Transactional outbox + Celery background work**: domain writes commit with an outbox row; a relay publishes to Redis-backed Celery queues (RabbitMQ swappable via `CELERY_BROKER_URL`); workers process ingestion and optional Redis GEO sync; beat runs retention. Retries use exponential backoff and a dead-letter state; local/test default to eager inline delivery with no broker.
- **`Idempotency-Key` replay layer**: reusable `idempotency_records` table + DRF mixin on `POST /prices/manual`, `POST /shops` and `POST /ingest/jobs/{id}/confirm`; same request replays the stored 2xx envelope with `Idempotency-Replayed: true`, conflicts/in-progress return 409.
- **Uniform API envelope**: every `/api/v1/*` response is `{"success", "data", "error", "meta"}` (health probes stay plain); endpoint payloads live under `data`.
- **Optional read scaling**: catalog discovery reads can use an async streaming replica; writes and migrations stay on the primary.
- **Fail-closed settings, pre-parse upload caps, parameterized SQL, DB-enforced invariants**, and deterministic tests with no external services.

**Scope guardrails / non-goals:** no checkout, payments, orders, stock, POS, tax invoices, fiscal numbering, IRD/CBMS e-billing, delivery logistics, or frontend/PWA; no user auth/OTP yet (writes/confirm use the `X-Admin-Token` gate; ingestion uses an internal demo submitter); no live AI adapters (`GEMINI_API_KEY` / `OPENAI_API_KEY` are reserved env knobs; the shipped extractor is deterministic JSON/transcript parsing); Redis GEO/Meilisearch/OSRM are optional and fallback-protected; PgBouncer/Patroni and multi-primary are out of scope. The idempotency layer is a generic retry-safety primitive — **no payment gateway, order or stock API is implemented**; those are future consumers of the same mechanism.

## 2. System context

```mermaid
flowchart LR
    subgraph Clients
        Shopper["Shopper / merchant client / curl"]
    end
    subgraph Edge["Ingress (optional profile: caddy)"]
        Caddy["Caddy 2<br/>TLS when CADDY_DOMAIN is public<br/>/health and /api/*"]
    end
    Web["Django 5.2 + DRF on Gunicorn :8000<br/>api · services · catalog · outbox · idempotency · config"]
    PG[("PostgreSQL 16 primary<br/>PostGIS · pg_trgm · pgvector<br/>pg_uuidv7 · uuid-ossp<br/>+ outbox_events · idempotency_records")]
    Replica[("PostgreSQL streaming replica<br/>optional profile: replica")]
    Redis[("Redis 7<br/>DB 1: Celery broker (default)<br/>DB 0: optional GEO read index")]
    Relay["relay: publish_outbox --loop"]
    Worker["Celery worker + beat<br/>queues ingest/indexing/maintenance"]
    Meili[("Meilisearch<br/>optional search index")]
    OSRM[("OSRM<br/>optional routing")]
    AI["Gemini / OpenAI<br/>keys reserved; no live adapters"]

    Shopper -->|HTTPS or loopback HTTP| Caddy
    Shopper -.->|direct web port 8000 in Compose demo| Web
    Caddy -->|reverse_proxy web:8000| Web
    Web -->|"domain + outbox + idempotency writes (same txn)"| PG
    PG -.->|async WAL streaming| Replica
    Web -.->|discovery reads via router| Replica
    Relay -->|claim due outbox rows| PG
    Relay -->|"dispatch outside txn"| Redis
    Worker -->|consume tasks; job status, GEO sync| PG
    Worker -.->|GEO_BACKEND=redis| Redis
    BG["worker/beat/relay"] -.->|CELERY_BROKER_URL alternative| AMQP["RabbitMQ (optional swap)"]
    Web -.->|SEARCH_BACKEND=meilisearch| Meili
    Web -.->|ROUTING_PROVIDER=osrm| OSRM
    Web -.->|future adapters| AI
```

| Dependency | Role / default | Failure behavior |
| --- | --- | --- |
| PostgreSQL 16 + extensions | Authoritative store and search/geo engine; also outbox + idempotency tables; required | API cannot serve data without it; outbox rows stay pending until the DB recovers |
| Streaming replica | Optional (`replica` profile / `POSTGRES_REPLICA_HOST`); discovery reads | Read querysets retry once on primary on `OperationalError`/`InterfaceError` |
| Redis 7 | Present in Compose; Celery broker on DB 1 by default; optional GEO index on DB 0 when `GEO_BACKEND=redis` | Broker down: relay retries dispatch with backoff and dead-letters after `OUTBOX_MAX_ATTEMPTS`; GEO errors/empty hits fall back to PostGIS (worker logs Redis failure) |
| Celery worker / beat / relay | Compose services built from the web image | Worker crash: acks-late redelivery + stuck-processing purge; relay crash: claim lease expires and another pass reclaims; beat missed runs wait for next schedule |
| RabbitMQ | Not shipped; optional swap by `CELERY_BROKER_URL=amqp://...` | Same retry/dead-letter semantics; Redis-only `visibility_timeout` omitted automatically |
| Meilisearch | Off (`SEARCH_BACKEND=postgres`) | Lazy probe/query errors fall back to Postgres |
| OSRM | Off (`ROUTING_PROVIDER=haversine`) | Per-call timeout, then Haversine × 1.35 |
| Gemini / OpenAI | Keys empty; adapters not implemented | Not required for startup or tests |

## 3. Container and deployment view

```mermaid
flowchart TD
    subgraph Compose["Docker Compose stack (single VPS, bridge network)"]
        subgraph Core["core services (always on)"]
            Web["web: kambhaau/web:local<br/>non-root app, Gunicorn :8000<br/>127.0.0.1:8000"]
            Worker["worker: same image<br/>celery -A config worker<br/>queues ingest,indexing,maintenance"]
            Beat["beat: same image<br/>celery -A config beat"]
            Relay["relay: same image<br/>python manage.py publish_outbox --loop"]
            PG[("postgres-primary<br/>postgres_data<br/>127.0.0.1:5432")]
            Redis[("redis:7-alpine, appendonly<br/>redis_data<br/>127.0.0.1:6379<br/>DB1 broker / DB0 optional GEO")]
        end
        subgraph ReplicaProfile["profile replica (off by default)"]
            Rep[("postgres-replica<br/>postgres_replica_data<br/>127.0.0.1:5433")]
        end
        subgraph CaddyProfile["profile caddy (off by default)"]
            Caddy["caddy:2-alpine<br/>80 / 443 / 443-udp<br/>caddy_data + caddy_config"]
        end
    end
    Caddy -->|"reverse_proxy web:8000"| Web
    Web -->|"entrypoint: migrate + rebuild_read_indexes"| PG
    Web -->|"SQL via psycopg pool; domain+outbox txn"| PG
    Web -.->|"depends_on healthy"| Worker
    Worker -->|"wait web healthy + redis healthy"| Web
    Relay -->|"claim + mark published"| PG
    Relay -->|"dispatch Celery tasks"| Redis
    Redis -->|"queues"| Worker
    Beat -->|"schedule maintenance"| Redis
    Worker -->|"job updates, geo sync"| PG
    PG -.->|"WAL streaming; pg_basebackup -R"| Rep
    Web -.->|"replica alias reads when configured"| Rep
    Web -.->|"GEO_BACKEND=redis (DB 0)"| Redis
    Worker -.->|"GEO_BACKEND=redis (DB 0)"| Redis
```

| Service | Image / build | Ports / volumes | Notes |
| --- | --- | --- | --- |
| `web` | `Dockerfile`: Python 3.12 slim, non-root `app` | `127.0.0.1:${WEB_HOST_PORT:-8000}:8000`; no volume | Entrypoint runs `migrate` + best-effort `rebuild_read_indexes`, then Gunicorn `config.wsgi:application`, `${GUNICORN_WORKERS:-3}` sync workers, timeout 60 |
| `worker` | same image/build, Compose overrides entrypoint to `/opt/venv/bin/celery` | no published port; healthcheck disabled | `celery -A config worker -l info -Q ingest,indexing,maintenance --concurrency=${CELERY_WORKER_CONCURRENCY:-2}`; depends on `web` healthy + `redis` healthy (never migrates); `restart: unless-stopped` |
| `beat` | same image/build, entrypoint `/opt/venv/bin/celery` | no published port; healthcheck disabled | `celery -A config beat -l info`; schedule lives in settings (UTC): ingest/outbox purges daily, idempotency purge hourly; depends on `web` healthy + `redis` healthy |
| `relay` | same image/build, entrypoint `/opt/venv/bin/python` | no published port; healthcheck disabled | `manage.py publish_outbox --loop --interval ${OUTBOX_POLL_INTERVAL_SECONDS:-1} --batch-size ${OUTBOX_BATCH_SIZE:-100}`; depends on `web` healthy + `redis` healthy |
| `postgres-primary` | `ops/postgres`: PG16 + PostGIS + pg_trgm + pgvector + pg_uuidv7 + uuid-ossp | `127.0.0.1:${POSTGRES_HOST_PORT:-5432}:5432`; `postgres_data` | `wal_level=replica`, `max_wal_senders=5`, `max_replication_slots=5`, `hot_standby=on`; init creates extensions + replication role |
| `postgres-replica` | same image, custom entrypoint | `127.0.0.1:${POSTGRES_REPLICA_HOST_PORT:-5433}:5432`; `postgres_replica_data` | Profile `replica`; empty data dir runs `pg_basebackup -R` via 0600 `PGPASSFILE`; never migrated directly |
| `redis` | `redis:7-alpine` | `127.0.0.1:${REDIS_HOST_PORT:-6379}:6379`; `redis_data` | Runs by default; read path only when `GEO_BACKEND=redis` |
| `caddy` | `caddy:2-alpine` | `80`, `443`, `443/udp`; `caddy_data`, `caddy_config` | Profile `caddy`; proxies `/health` and `/api/*` to `web:8000`, 404 otherwise, adds security headers; `CADDY_DOMAIN=localhost` = plain HTTP, no ACME |

`web` depends on primary and Redis being healthy. `worker`, `beat` and `relay` reuse the built web image, override the entrypoint so they never run migrations or rebuild derived indexes, publish no ports, disable the inherited HTTP healthcheck, and depend on `web` being healthy (migrations already applied) plus Redis healthy. Both optional profiles (`replica`, `caddy`) are off by default; `scripts/deploy.sh` is idempotent and `ENABLE_REPLICA=1` adds `--profile replica`; `docker compose up -d --build` starts the default services including worker/beat/relay. The benchmark run predates these three containers and used a separate `kambhaau-django-perf` Compose project: web host ports removed for `--scale web=4`, Caddy on `127.0.0.1:8080`, results kept locally. Its load-test harness is not distributed in this repository; methodology and results are in [`performance.md`](performance.md).

**CI/CD (GitHub Actions):** `ci.yml` (push/PR) installs runtime+dev requirements with `uv` (now including `celery[redis]`), runs `manage.py check` for test/local-dev/production-dummy settings, `pytest`, `bash -n` on shell scripts, and `docker compose config` validation for default/replica/caddy profiles (default includes worker/beat/relay). `deploy.yml` (push to `main` or dispatch; `production` environment) validates secrets/`APP_DIR`, SSHs with pinned `known_hosts` + key, checks out the exact `github.sha` detached, runs `scripts/deploy.sh`, optionally checks `vars.APP_URL/health`. `release.yml` (push to `main` or dispatch) runs python-semantic-release v9: Conventional Commits → version bump, `CHANGELOG.md`, commit/tag, GitHub Release; skips `chore(release):` heads. The repository is prepared for portfolio review; deploys/releases run via GitHub Actions once secrets/variables are configured. Integration tests and benchmarks are not run in CI. Full runbook, secrets, DNS/TLS, replica operations and rollback: [`deployment.md`](deployment.md).

## 4. Django module architecture

```mermaid
flowchart TD
    Client[REST client] --> Edge["optional Caddy"]
    Edge --> API
    subgraph Django["Django processes (web: Gunicorn sync; worker/beat/relay: Celery/management)"]
        API["api<br/>views · serializers · responses · permissions<br/>middleware · exceptions · urls"]
        SVC["services<br/>optimizer · search_service · search_cache<br/>matcher · privacy · ingest · job_store<br/>geo · meili · osrm_client · maintenance · tasks"]
        CAT["catalog<br/>models · custom QuerySets/Managers<br/>migrations · management commands · seed"]
        OUT["outbox<br/>models · managers · enums<br/>relay · publish_outbox command"]
        IDEM["idempotency<br/>models · managers · enums<br/>IdempotentWriteMixin · exceptions"]
        CFG["config<br/>settings package · celery app<br/>routers · urls · wsgi/asgi"]
    end
    API --> SVC
    API --> CAT
    API --> IDEM
    SVC --> CAT
    SVC --> OUT
    OUT --> SVC
    CFG --> SVC
    API --> CFG
    SVC --> CFG
    CAT -->|"ORM + parameterized raw SQL"| PG[("PostgreSQL 16 primary<br/>+ outbox_events · idempotency_records")]
    CAT -.->|"discovery reads via router"| REP[("PostgreSQL replica (optional)")]
    OUT -.->|"dispatch via Celery (relay)"| Broker[("Redis DB1 / RabbitMQ (optional swap)")]
    SVC -.->|"Celery tasks (worker)"| Broker
    CAT -.->|"GEO_BACKEND=redis"| Redis[("Redis DB0 (optional GEO)")]
    SVC -.->|"GEO_BACKEND=redis (worker)"| Redis
    CAT -.->|"SEARCH_BACKEND=meilisearch"| Meili[("Meilisearch (optional)")]
    SVC -.->|"ROUTING_PROVIDER=osrm"| OSRM[("OSRM (optional)")]
```

| Path | Responsibility |
| --- | --- |
| `api/views.py`, `api/urls.py` | Thin sync DRF views for `/api/v1/*`: validate → manager/service → `success(data)` envelope. Ingestion upload writes job+outbox in one txn and returns 202 (no inline matching). Protected writes inherit `IdempotentWriteMixin`. |
| `api/responses.py` | One envelope helper: `success(data, status)` → `{"success", "data", "error": null, "meta": {}}`; `error_payload` builds the matching error envelope |
| `api/serializers.py` | Request validators (ranges, enums, finite numbers, limits) + response serializers |
| `api/permissions.py`, `api/middleware.py`, `api/exceptions.py` | Fail-closed `RequireAdmin`; pre-parse `PayloadTooLargeMiddleware` (413 in the envelope); error envelope + error-code overrides (`idempotency_*`), 422 mapping, JSON 400/404/500 handlers |
| `catalog/models.py`, `catalog/managers.py` | Seven ORM models + constraints (the six original + `ingestion_jobs`; outbox/idempotency models live in their apps); all catalog data access, annotations, ordering, replica fallback, primary-only writes, PostGIS/FTS raw SQL; `Shop.register` writes shop + `shop.registered` outbox in one txn |
| `catalog/migrations/0001_initial.py`, `0002_postgres_objects.py`, `0003_ingestionjob_pending_input_json.py` | Portable schema; vendor-guarded PostgreSQL-only extensions/columns/indexes/trigger; nullable transient `pending_input_json` |
| `catalog/ids.py`, `catalog/seed_data.py`, `catalog/pilot_seed.json` | UUIDv7 helper (shared by all PKs); deterministic synthetic catalog (150 staples, 10 shops, 1500 prices) |
| `catalog/management/commands/` | `seed_staples` (idempotent, `--dry-run`, `--count`); `rebuild_read_indexes`; `purge_ingest_jobs` (thin CLI over `services.maintenance.purge_ingest_jobs`, optional `--stuck-minutes`) |
| `outbox/models.py`, `outbox/managers.py`, `outbox/enums.py`, `outbox/relay.py` | `OutboxEvent` + custom QuerySet (`enqueue`, `pending`, `due`, `claim_batch` with SKIP LOCKED/guarded fallback, `mark_published`, `mark_attempt_failed`, `purge_expired`); typed `StrEnum`s + frozen `RelayCounts`/`AttemptResult`; relay dispatch/backoff/dead-letter and eager `schedule_outbox_dispatch()` |
| `outbox/management/commands/publish_outbox.py` | Single-pass or `--loop` relay runner with SIGTERM/SIGINT graceful stop and transient-error survival; Compose `relay` service runs `--loop` |
| `idempotency/models.py`, `managers.py`, `enums.py`, `mixins.py`, `exceptions.py` | `IdempotencyRecord` + custom QuerySet (`claim`, `complete`, `purge_expired`) returning typed `ClaimResult`/`StrEnum`; DRF mixin (header validation, SHA-256 fingerprint, claim/handler/complete in one txn, replay header, 409 errors) |
| `services/optimizer.py` | Pure landed-cost math, travel modes, freshness, ranking, best 2-stop split; routing injected |
| `services/search_service.py`, `search_cache.py` | Pure bilingual normalization/scoring; per-worker bounded FIFO cache (512 entries, TTL 15 s) |
| `services/matcher.py`, `privacy.py` | SHA-256 hashed 768-dim embeddings + cosine ≥ 0.88; regex PII redaction (request staging and worker) |
| `services/ingest.py`, `job_store.py` | `stage_candidates` (request decode + pre-redaction), worker `process_ingestion_job` / `fail_ingestion_job`, typed `InputType`/`JobStatus`/`SourceType` enums, DB-backed job store, transactional `confirm_job` |
| `services/maintenance.py`, `services/tasks.py` | Retention use cases shared by commands/beat; Celery tasks `process_ingestion` (retry/backoff), `sync_shop_geo`, `purge_ingest_jobs_task`, `purge_outbox_task`, `purge_idempotency_task` |
| `services/geo.py`, `meili.py`, `osrm_client.py` | Optional clients with timeouts/fallback: Redis GEO, Meilisearch (lazy 30 s probe), OSRM |
| `config/settings/*`, `config/celery.py`, `routers.py`, `urls.py`, `{wsgi,asgi}.py` | Environment split + Celery/outbox/idempotency knobs (broker URL env-swappable); Celery app with task routes/beat; `PrimaryReplicaRouter`; root URLs/handlers; production default for WSGI/ASGI |

> **Data access rule: custom QuerySets/Managers, NO repository layer.** Every model assigns `objects = <Model>QuerySet.as_manager()`; there is no `repository` module or repository pattern. Chainable methods return cloned querysets; terminal methods document evaluation. All SQL/data logic lives in `catalog/managers.py`. Dependency direction: `api` → managers/models/services; `services` → settings and lazily models; models/managers never import `api`.

```python
shops = Shop.objects.active().nearby(27.67, 85.32, 3.0)
ranked = CanonicalProduct.objects.search_ranked("chaamal", 20)
prices = ShopPrice.objects.for_basket(product_ids=ids, shop_ids=shop_ids).execute_or_fallback()
lowest = ShopPrice.objects.available().for_shops(near_ids).for_products(page_ids).lowest_per_product()
ShopPrice.objects.bulk_upsert_with_history(entries)
User.objects.bump_trust(user_id)
```

| Model | QuerySet | Chainable | Terminal / purpose |
| --- | --- | --- | --- |
| `User` | `UserQuerySet` | `merchants()`, `shoppers()` | `bump_trust(user_id)` — `F()` increment on write DB |
| `Shop` | `ShopQuerySet` | `active()`, `verified()` | `nearby(lat, lng, radius_km)` — PostGIS/Redis/SQLite read with `distance_km`; `register(...)` — primary insert + `shop.registered` outbox row in one txn (Redis GEO sync runs in the worker); `rebuild_geo_index()` |
| `CanonicalProduct` | `CanonicalProductQuerySet` | `by_ids(ids)` | `search_candidates(q, limit)` — Meili/Postgres/SQLite prefilter; `search_ranked(q, limit)` — overfetch ×3 + scoring |
| `ShopPrice` | `ShopPriceQuerySet` | `available()`, `for_shops(ids)`, `for_products(ids)`, `for_basket(product_ids, shop_ids)` | `lowest_per_product()` — `MIN(price_npr)`; `bulk_upsert_with_history(entries)` — atomic upsert + history |
| `PriceHistory` | `PriceHistoryQuerySet` | `for_shop_product(shop_id, product_id)` | Ordered newest first |
| `IngestionJob` | `IngestionJobQuerySet` | `for_user(user_id)`, `by_id(job_id)` | `by_id` returns `none()` for malformed UUIDs; `pending_input_json` is worker-only transient input |
| `OutboxEvent` | `OutboxEventQuerySet` | `pending()`, `due(now)`, `claimable(now, timeout)` | `enqueue(...)` idempotent on `dedupe_key`; `claim_batch(limit, now, timeout)`; `mark_published(ids, now)`; `mark_attempt_failed(...)` → `AttemptResult`; `purge_expired(...)` |
| `IdempotencyRecord` | `IdempotencyRecordQuerySet` | `claim(scope, key, ...)`, `complete(record_id, ...)`, `purge_expired(now)` | `claim` returns `ClaimResult(record, IdempotencyClaimOutcome)`; guarded stale-lease takeover; unique `(scope, key)` |

`KambhaauQuerySet` shared helpers: `execute_or_fallback()` evaluates on the routed DB and retries once on `default` only for `OperationalError`/`InterfaceError` (no self-retry on `default`); `_write_db()` resolves `router.db_for_write`, so writes never land on a standby even after `.using("replica")`.

**Pure services vs orchestration:** `optimizer`, `search_service`, `matcher` and `privacy` are pure (testable with unsaved objects); `geo`, `meili`, `osrm_client` are timeout/fallback clients; `search_cache` is in-process state. `ingest` + `job_store` are deliberate orchestration composing catalog managers (`IngestionJob`, `ShopPrice.bulk_upsert_with_history`, `User.bump_trust`) inside one transaction; `services.maintenance` holds retention use cases; `services.tasks` are thin Celery wrappers; outbox/idempotency managers own their own row state (no repository layer).

## 5. Data model

```mermaid
erDiagram
    users |o--o{ shops : "owns (optional)"
    users |o--o{ shop_prices : "submits (optional)"
    users |o--o{ price_history : "submits (optional)"
    users ||--o{ ingestion_jobs : "submits"
    shops ||--o{ shop_prices : "lists"
    canonical_products ||--o{ shop_prices : "priced at"
    shops ||--o{ price_history : "records"
    canonical_products ||--o{ price_history : "tracks"
    shops |o--o{ ingestion_jobs : "target (optional)"
    outbox_events }o..|| ingestion_jobs : "aggregate_id (logical)"
    outbox_events }o..|| shops : "aggregate_id (logical)"

    users {
        uuid id PK
        string phone_number UK
        string role
        int trust_score
    }
    shops {
        uuid id PK
        uuid owner_id FK
        string name
        float lat
        float lng
        bool is_active
        geography location
    }
    canonical_products {
        uuid id PK
        string name_en
        string name_ne
        jsonb aliases
        decimal unit_value
        string unit_type
        tsvector search_tsv
        vector search_embedding
    }
    shop_prices {
        uuid id PK
        uuid shop_id FK
        uuid product_id FK
        decimal price_npr
        bool in_stock
        string source_type
        uuid submitted_by_id FK
        datetime verified_at
    }
    price_history {
        uuid id PK
        uuid shop_id FK
        uuid product_id FK
        decimal price_npr
        string source_type
        datetime recorded_at
    }
    ingestion_jobs {
        uuid id PK
        uuid user_id FK
        uuid shop_id FK
        string input_type
        string status
        jsonb raw_extracted_json
        jsonb pending_input_json
        datetime committed_at
    }
    outbox_events {
        uuid id PK
        string event_type
        string aggregate_type
        uuid aggregate_id
        json payload
        string dedupe_key UK
        datetime created_at
        datetime available_at
        datetime published_at
        datetime failed_at
        int attempts
        text last_error
        datetime claimed_at
    }
    idempotency_records {
        uuid id PK
        string scope
        string key
        string request_hash
        string status
        int response_status
        json response_body
        datetime created_at
        datetime updated_at
        datetime expires_at
    }
```

- **Fields/constraints:** `shops.location` is PG-only `GEOGRAPHY(Point,4326)` backfilled from `(lng, lat)` and synced by `trg_shops_location`; `lat`/`lng` stay portable. `aliases` is JSONB (JSON on SQLite); `unit_type` ∈ `kg|g|l|ml|pcs|pack`; `price_npr > 0`; `confidence_score` 0–1; `source_type` ∈ `merchant_manual|merchant_voice|merchant_ocr|crowd_receipt|crowd_manual`; `input_type` ∈ `voice|receipt_photo|shelf_photo|shopping_list_photo`; `status` ∈ `pending|processing|needs_review|completed|failed`. Unique `users.phone_number` and `(shop, product)`; checks cover role, lat/lng, unit value/type, price, enums, confidence. FKs: owner/submitted_by nullable `SET_NULL`; price/history shop+product `CASCADE`; `ingestion_jobs.user` NOT NULL `CASCADE`, `shop` nullable `SET_NULL`.
- **Search/vector/job fields:** `search_tsv` (PG generated STORED `tsvector`) weights `name_en`/`name_ne` A, `brand`/aliases B, `category` C. `search_embedding VECTOR(768)` is schema-ready for future embeddings; no current query reads it. `raw_extracted_json` stores only **redacted** final item dicts; `pending_input_json` holds transient redacted, unvalidated candidate dicts staged by the request (never exposed by the API, cleared by the worker); `committed_at` is the once-only confirm marker, `completed_at` records completion.
- **Outbox/idempotency fields:** `outbox_events` (7th write-side table): event type/aggregate/payload, unique nullable `dedupe_key`, availability/claim/publish/fail timestamps, `attempts >= 0`, truncated `last_error` (1000 chars). `idempotency_records` (8th table): unique `(scope, key)`, non-empty scope/key checks, `status ∈ in_progress|completed`, SHA-256 `request_hash`, nullable `response_status`/`response_body` (full API envelope), timestamps + `expires_at`.
- **UUIDv7:** all eight PKs are app-generated `catalog.ids.new_uuid()` (`uuid-utils.uuid7()`); the six original tables also get PG defaults `uuid_generate_v7()` from `pg_uuidv7` in migration 0002. `outbox_events` and `idempotency_records` are always inserted by Django with the app default (no DB-side default needed). Time-ordered IDs keep inserts local and sortable; never v4 or integer IDs (API contract enforces UUID parsing).
- **Migrations:** `catalog/0001_initial.py` is portable (SQLite + PG); `catalog/0002_postgres_objects.py` is raw SQL guarded by `vendor == "postgresql"` (no-op on SQLite): extensions (`postgis`, `pg_trgm`, `vector`, `uuid-ossp`, `pg_uuidv7`), UUIDv7 defaults, immutable `kambhaau_alias_text(jsonb)` helper (non-array JSONB → `''`), `location` backfill + trigger + GIST, generated `search_tsv` + GIN/trigram indexes, `VECTOR(768)` + HNSW, covering partial price index, and portable index re-declarations. `catalog/0003_ingestionjob_pending_input_json.py` adds the nullable staging field; `outbox/0001_initial.py` and `idempotency/0001_initial.py` are portable new tables with their partial/cleanup indexes and constraints. `ops/postgres/init/001-extensions.sql` mirrors fresh-volume extension setup. Migrations run only on primary; the replica receives DDL via WAL replay.

**Indexes**

| Index | Definition | Why |
| --- | --- | --- |
| `idx_shops_location` | GIST on `shops.location` | `ST_DWithin` radius + `ST_Distance` ordering |
| `idx_shops_active` | Partial `shops(is_active) WHERE is_active = TRUE` | Cheap active-shop filter |
| `idx_products_tsv` | GIN on `canonical_products.search_tsv` | Prefix `to_tsquery('simple', …)` FTS |
| `idx_products_name_trgm`, `idx_products_name_ne_trgm`, `idx_products_aliases_trgm` | GIN `name_en gin_trgm_ops`; GIN `name_ne gin_trgm_ops`; GIN `kambhaau_alias_text(aliases) gin_trgm_ops` | Trigram fallback for English, Devanagari and romanized aliases |
| `idx_canonical_products_name_en` | B-tree `name_en` | Deterministic name ordering/tie-breaks |
| `idx_products_embedding` | HNSW on `search_embedding vector_cosine_ops` | Schema-ready future vector search; unused today |
| `uq_shop_prices_shop_product` | Unique `(shop_id, product_id)` | One price per shop/product; upsert key |
| `idx_shop_prices_shop_product` | Partial covering `(shop_id, product_id) INCLUDE (price_npr, verified_at) WHERE in_stock = TRUE` | Index-only scoped `MIN(price)` for nearby shops × page products |
| `idx_shop_prices_product`, `idx_shop_prices_shop`, `idx_shop_prices_verified_at` | Partial `(product_id) WHERE in_stock = TRUE`; B-tree `(shop_id)`; B-tree `(verified_at DESC)` | In-stock product lookup, prices by shop, freshness ordering |
| `idx_price_history_lookup` | B-tree `(shop_id, product_id, recorded_at DESC)` | Newest-first price history |
| `idx_ingestion_jobs_user` | B-tree `(user_id, created_at DESC)` | Jobs per user newest first |
| `idx_outbox_pending_due` | Partial `outbox_events(available_at, created_at) WHERE published_at IS NULL AND failed_at IS NULL` | Relay claim query scanning only pending due rows |
| `idx_outbox_created_at` | B-tree `outbox_events(created_at)` | Row age/audit lookup (retention filters `published_at`/`failed_at` instead) |
| `uq_idempotency_scope_key` | Unique `idempotency_records(scope, key)` | Serialises concurrent claims for one key; replay lookup key |
| `idx_idempotency_expires_at` | B-tree `idempotency_records(expires_at)` | Hourly purge of expired records |

`pg_trgm.similarity_threshold=0.25` is set at connection startup via `-c pg_trgm.similarity_threshold=0.25` in `build_databases()`.

## 6. Request flows

Every `/api/v1/*` response in the diagrams below is wrapped by `api/responses.py`: success bodies are `{"success": true, "data": <payload>, "error": null, "meta": {}}`, errors are `{"success": false, "data": null, "error": {"code", "message", "details"}, "meta": {}}` (HTTP status unchanged). `GET /health` and `/api/v1/health` are the documented plain-`{"status":"ok"}` exception.

### 6.1 Search with coordinates

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as Caddy optional
    participant V as SearchView
    participant Q as Catalog managers
    participant Cache as search_cache
    participant DB as Replica / primary fallback
    C->>G: GET /api/v1/search?q=chaamal&lat=27.67&lng=85.32&radius_km=3&limit=10
    G->>V: reverse_proxy web:8000
    V->>V: validate params (q 1..120, lat/lng pair, radius <=10, limit 1..20)
    V->>Cache: get((q, lat, lng, radius_km, limit))
    alt cache hit
        Cache-->>V: SearchResponse
        V-->>C: 200 JSON (no DB)
    else cache miss
        opt coordinates supplied
            V->>Q: Shop.objects.active().nearby(lat, lng, radius)
            Q->>DB: PostGIS ST_DWithin + ST_Distance (GIST)
            Note over Q,DB: OperationalError / InterfaceError -> retry once on primary
            DB-->>V: active shops sorted by distance_km, id
        end
        V->>Q: CanonicalProduct.objects.search_ranked(q, limit)
        Q->>DB: prefix to_tsquery('simple', token:*) on search_tsv (GIN), overfetch limit*3
        alt prefix returned zero rows
            Q->>DB: pg_trgm % on name_en / name_ne / kambhaau_alias_text(aliases)
            DB-->>Q: trigram candidates
        end
        Q->>Q: score >= 0.25, sort (-score, name_en), cap limit
        opt coords and scored results
            V->>Q: ShopPrice.objects.available().for_shops(near_ids).for_products(page_ids).lowest_per_product()
            Q->>DB: MIN(price_npr) per product, in_stock only
            DB-->>V: {product_id: min_nearby_price_npr}
        end
        V->>Cache: set(key, SearchResponse) with TTL 15s
        V-->>C: 200 JSON (min price null without coords)
    end
```

No coordinates → `min_nearby_price_npr` null and nearby/price queries skipped. Price enrichment is deferred to the final page product IDs × nearby shop IDs using the partial covering index. Cache key is the accepted `(q, lat, lng, radius_km, limit)` tuple per worker; hits skip DB work and may return prices up to 15 s old (`SEARCH_CACHE_TTL_SECONDS=0` disables).

### 6.2 Basket optimization

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as Caddy optional
    participant V as OptimizeBasketView
    participant Q as Catalog managers
    participant DB as Replica / primary fallback
    participant O as optimize_basket (pure)
    participant RT as Routing callable
    C->>G: POST /api/v1/basket/optimize JSON
    G->>V: reverse_proxy web:8000
    V->>V: validate ranges, travel_mode, 1..100 items, qty > 0, UUIDs
    V->>Q: Shop.objects.active().nearby(user_lat, user_lng, candidate_radius_km(radius, travel_mode))
    Q->>DB: PostGIS nearby on replica; fallback primary
    DB-->>V: shops with distance_km
    V->>Q: CanonicalProduct.objects.by_ids(product_ids).execute_or_fallback()
    Q->>DB: SELECT canonical products
    DB-->>V: products
    V->>Q: ShopPrice.objects.for_basket(product_ids, shop_ids).execute_or_fallback()
    Q->>DB: available() in-stock prices scoped to candidate shops x items
    DB-->>V: prices
    V->>O: optimize_basket(request, shops, products, prices, route, staleness_days=14)
    O->>O: filter eligible by haversine <= candidate radius; build complete/partial line sets
    O->>RT: route([origin, shop, origin]) for complete and top-5 partial options
    Note over RT: haversine default = no external calls; osrm = timeout + per-call fallback
    RT-->>O: RouteResult(km, source)
    O->>O: rank complete results; cap partials at 5; enumerate split pairs if allowed
    O->>O: each item to cheaper stop; sort pairs by subtotal; prune subtotal >= best total
    O->>RT: route([origin, shop_a, shop_b, origin]) for non-pruned split candidates
    RT-->>O: RouteResult
    O-->>V: BasketOptimizeResponse(results, partial_options, best_split, routing, count)
    V-->>C: 200 JSON
```

Routing is sequential through one `httpx.Client` per request; default `haversine` makes zero external calls. `routing="osrm"` only when every lookup used OSRM, else `"haversine_fallback"`. No DB transaction spans routing.

### 6.3 Voice/photo ingestion (async worker) and confirmation

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant M as PayloadTooLargeMiddleware
    participant V as Ingest view
    participant X as ingest service
    participant DB as PostgreSQL primary
    participant R as Outbox relay
    participant B as Broker (Redis DB1 / AMQP)
    participant W as Celery worker (queue ingest)
    Note over C,DB: Phase 1 - request stages the job + outbox event and returns 202
    C->>M: POST /api/v1/ingest/voice or /image (file, optional shop_id)
    M->>V: Content-Length <= MAX_REQUEST_BODY_BYTES
    Note over M: oversized unsafe request -> 413 envelope before parsing; chunked JSON over DATA_UPLOAD_MAX_MEMORY_SIZE -> 413; chunked multipart without Content-Length parses empty FILES -> 422 missing file
    V->>V: validate form/shop/file/MIME/size; read into memory; decode JSON/transcript; drop unknown keys; pre-redact strings
    V->>DB: BEGIN
    V->>X: create pending job (pending_input_json = redacted candidates, status=pending)
    V->>DB: enqueue outbox ingestion.requested (dedupe ingestion.requested:<job_id>, payload {"job_id"})
    V->>DB: COMMIT (domain row + outbox row atomically)
    alt local/test eager (CELERY_TASK_ALWAYS_EAGER=true)
        V->>R: schedule_outbox_dispatch() runs one relay pass inline after commit
    else production (eager=false)
        Note over V,R: row waits for the relay service / publish_outbox --loop
    end
    V-->>C: 202 envelope data {"job_id", "status": "pending"}
    Note over C,DB: Raw upload bytes are never persisted or written to disk by the app
    Note over R,W: Phase 2 - relay -> broker -> worker
    R->>DB: claim_batch (SKIP LOCKED / guarded UPDATE, claimed_at=now)
    R->>B: task.delay(job_id) outside any DB transaction
    alt dispatch accepted
        R->>DB: mark_published -> published_at=now, claimed_at=NULL
    else dispatch raised
        R->>DB: mark_attempt_failed -> attempts+1, last_error, available_at=now+min(2^attempts, cap)
        Note over R,DB: attempts >= OUTBOX_MAX_ATTEMPTS -> failed_at=now (dead-letter); claimed_at cleared
    end
    B->>W: deliver process_ingestion(job_id) (acks-late, prefetch 1)
    W->>DB: load job; terminal -> no-op; else status=processing
    W->>W: validate staged candidates strictly; redact again; match up to 500 products (cosine >= 0.88)
    W->>DB: save redacted items, status=needs_review, clear pending_input_json (or failed + error_message)
    Note over W,DB: invalid input fails immediately; transient errors retry up to 3 times then job failed; processing rows are re-runnable
    Note over C,DB: Phase 3 - polling, review and one-tap confirm (sync)
    C->>V: GET /api/v1/ingest/jobs/{job_id}
    V->>DB: IngestionJob.objects.by_id(job_id).first()
    V-->>C: 200 envelope data job (pending -> items []; needs_review/failed after worker; 404 unknown)
    C->>V: POST /api/v1/ingest/jobs/{job_id}/confirm (X-Admin-Token, optional Idempotency-Key)
    V->>V: RequireAdmin gate; validate confirm fields (before idempotency claim)
    V->>DB: one txn: claim idempotency row (if key) -> confirm_job -> complete idempotency -> COMMIT
    Note over V,DB: confirm_job locks job row; committed_at replay; validates everything; upserts prices/history; bumps trust; guarded update
    V-->>C: 200 envelope data completed job (or stored replay + Idempotency-Replayed: true)
```

- **Upload checks order:** `Content-Length > MAX_REQUEST_BODY_BYTES` (default `MAX_UPLOAD_BYTES + 65_536` = 10,065,536) → 413 envelope from middleware before parsing; then form validation (422) → optional `shop_id` existence (422) → file presence (422) → MIME allowlist (415) → per-file `MAX_UPLOAD_BYTES` (413). `FILE_UPLOAD_MAX_MEMORY_SIZE` equals the request cap so passing bodies stay in memory. Chunked requests without `Content-Length` bypass the header gate: chunked JSON/form bodies above `DATA_UPLOAD_MAX_MEMORY_SIZE` raise `RequestDataTooBig` → 413 via `handler400`; Django 5.2 parses a chunked multipart request with no `Content-Length` as empty `POST`/`FILES` (no 413, no spool), so ingest views return the normal 422 missing-file validation error; the per-file `MAX_UPLOAD_BYTES` check applies only to accepted uploaded files. `ALLOW_INSECURE_DEV=true` adds JSON/octet-stream MIME types locally. Raw upload bytes never leave request memory and are never persisted.
- **Request staging (deterministic extractor):** accepts a JSON array or `{"items": [...]}`; unknown client keys and client-supplied confidence are dropped; every string value is redacted and only flat scalar values are staged in `pending_input_json` on the pending job (never exposed by the API; nested values dropped). Non-finite JSON numbers (`NaN`/`Infinity`/`-Infinity`) become the JSON-safe `"NaN"` sentinel so staging never stores invalid JSON; the request still returns 202 pending and the worker rejects the item as non-finite (job `failed`). Decode + pre-redaction stay in the request because the bytes cannot cross processes unpersisted; validation, matching and persistence run in the worker.
- **Worker extraction (`services.tasks.process_ingestion`):** validates each candidate strictly (`raw_name` required; optional `normalized_name`, `brand`, `unit_value`, `unit_type`; `qty` default 1 (> 0); `price_npr` required (> 0); finite numbers; items must be objects), redacts again (phone/PAN/card/email-like markers) and matches up to 500 products via deterministic SHA-256 hashed 768-dim embeddings + cosine; ≥ 0.88 → `suggested_product_id`, `confidence=1.0`; else `suggested_product_id=null`, `confidence=round(score,3)`, `needs_review=true`. Success stores final redacted items in `raw_extracted_json`, clears `pending_input_json`, sets `needs_review`. Empty candidates → failed `"extraction produced no line items"`; invalid candidate → failed `"extraction failed: ValueError"` with `raw_extracted_json=[]`. Every success still requires confirm; prices are written only by confirm.
- **Worker retries/idempotency:** `process_ingestion` handles `pending` and `processing` jobs, returns terminal jobs unchanged (duplicate delivery no-op) and re-runs a `processing` job left by a crashed worker. Unexpected exceptions retry up to 3 times with `2,4,8 s` countdown (capped 60 s), then `fail_ingestion_job` marks the job failed with `"processing failed: <ExceptionType>"`. `acks-late`, `reject_on_worker_lost` and `prefetch_multiplier=1` apply globally. The retention purge marks `processing` jobs older than `INGEST_STUCK_MINUTES` (15) failed.
- **Confirm:** one primary transaction; with an optional `Idempotency-Key` the idempotency claim/complete wraps it (see 6.5). Lock job row; return replay if `committed_at` set (payload ignored); require `needs_review`; apply `resolutions` with bounds checks; require all items resolved and positive prices; validate every `canonical_product_id` exists before any write (unknown → 422 field detail `canonical_product_id`); resolve shop (supplied `shop_id` must match existing job shop, or be required/existing if job has none); build entries with `source_type` by `input_type`; upsert prices/history; bump non-demo submitter trust; guarded job update with rowcount == 1. Loser path re-fetches: committed → rollback duplicate writes and return committed; else raise + rollback. POST returns 202 with envelope `data: {"job_id","status":"pending"}` and GET returns the persisted state (`items: []` while pending).

### 6.4 Background processing: transactional outbox + Celery

```mermaid
flowchart LR
    subgraph RequestTxn["one DB transaction (web)"]
        W1["domain write<br/>ingestion_jobs / shops"] --> W2["outbox_events row<br/>(dedupe_key, payload)"]
    end
    W2 -->|COMMIT| Tbl[("outbox_events (primary)")]
    Tbl -->|"claim_batch(limit, now, claim_timeout)<br/>FOR UPDATE SKIP LOCKED on PG<br/>guarded UPDATE fallback on SQLite"| R["relay: publish_outbox --loop<br/>(or eager inline pass in local/test)"]
    R -->|"dispatch event OUTSIDE txn"| Q[("Celery broker<br/>Redis DB1 default / RabbitMQ via env")]
    Q -->|ingest| WK1["worker: process_ingestion<br/>-> job needs_review/failed"]
    Q -->|indexing| WK2["worker: sync_shop_geo<br/>-> Redis GEO (optional)"]
    Q -->|maintenance| WK3["worker: purge_ingest_jobs_task<br/>purge_outbox_task<br/>purge_idempotency_task"]
    R -.->|"success"| P["mark_published(ids, now)<br/>published_at, claimed_at=NULL"]
    R -.->|"exception"| F["mark_attempt_failed<br/>attempts+1, backoff 2^attempts capped, claimed_at=NULL<br/>attempts>=max -> failed_at (dead-letter)"]
    R -.->|"crash after claim"| Exp["claim lease expires after<br/>OUTBOX_CLAIM_TIMEOUT_SECONDS -> another relay reclaims"]
    WK1 -.->|"transient error"| Retry["task.retry up to 3 with backoff<br/>then fail_ingestion_job"]
```

- **Why an outbox:** a domain change and its event are one local DB transaction, so there is no dual-write window where a job/shop exists without an event or vice versa (and no network call inside the transaction). Dispatch happens only after commit, outside any transaction. Delivery is **at-least-once**: a crash after dispatch/mark-published can redeliver, so every task is idempotent (terminal job no-op, `GEOADD`/`HSET` upsert, purge deletes idempotent). `dedupe_key` makes producer retries idempotent (`ingestion.requested:<job_id>`, `shop.registered:<shop_id>`; unique, nullable); `enqueue` inserts inside a nested savepoint and catches unique `IntegrityError` to return the existing row, so duplicate/concurrent producers are safe inside the caller's transaction.
- **Claiming / concurrency:** `OutboxEventQuerySet.claim_batch(limit, now, claim_timeout)` filters pending (`published_at IS NULL AND failed_at IS NULL`), due (`available_at <= now`) and unclaimed-or-lease-expired (`claimed_at IS NULL OR claimed_at <= now - timeout`), ordered `(available_at, created_at, id)`. On PostgreSQL it locks with `select_for_update(skip_locked=True)` inside a short transaction; on SQLite it performs guarded per-row `UPDATE ... WHERE still claimable` and keeps only rows it updated. Multiple relay instances/containers claim disjoint rows; a crashed relay's rows become claimable after `OUTBOX_CLAIM_TIMEOUT_SECONDS` (60) and are redelivered.
- **Retry / dead-letter:** any dispatch exception increments `attempts`, stores `"<ExceptionType>: <message>"` truncated to 1000 chars and sets `available_at = now + min(2^attempts, OUTBOX_MAX_BACKOFF_SECONDS)` (defaults: 2, 4, 8, 16 s …, cap 3600). At `attempts >= OUTBOX_MAX_ATTEMPTS` (5) the row gets `failed_at = now` (dead-letter) and is never claimed again. Dispatch exceptions never abort the batch; other claimed rows still publish. Relay pass counts are a frozen `RelayCounts(claimed, published, retried, failed)` dataclass; per-row attempt results are `AttemptResult(outcome, attempts, available_at, failed_at)`; event types/outcomes/aggregates are `StrEnum`s (`OutboxEventType`, `OutboxAggregateType`, `OutboxAttemptOutcome`).
- **Event/task catalog:**

| Event type (`OutboxEventType`) | Producer (same txn) | Payload | Aggregate | Task (`services.tasks`) | Queue | Effect |
| --- | --- | --- | --- | --- | --- | --- |
| `ingestion.requested` | `POST /api/v1/ingest/voice|image` | `{"job_id": "<uuid>"}` | `ingestion_job` | `process_ingestion` | `ingest` | validates/matches staged candidates → job `needs_review`/`failed`; duplicate terminal no-op; retries 3× then failed |
| `shop.registered` | `Shop.objects.register` / `POST /api/v1/shops` | `{"shop_id": "<uuid>"}` | `shop` | `sync_shop_geo` | `indexing` | if `GEO_BACKEND=redis`, `add_shop` to Redis GEO; disabled/missing/inactive skipped; Redis error logged (no retry) |

| Beat task | Schedule (UTC) | Queue | Purpose |
| --- | --- | --- | --- |
| `purge_ingest_jobs_task` | daily 03:00 (`crontab(hour=3, minute=0)`) | `maintenance` | mark stale pending/processing jobs failed; delete failed/completed past 14 days and needs_review past 30 days |
| `purge_outbox_task` | daily 03:15 | `maintenance` | delete published rows whose `published_at` is older than `OUTBOX_RETENTION_DAYS` (7) and dead-lettered rows whose `failed_at` is older than `OUTBOX_FAILED_RETENTION_DAYS` (30); pending/retrying rows are never deleted |
| `purge_idempotency_task` | hourly at :30 (`crontab(minute=30)`) | `maintenance` | delete `idempotency_records` past `expires_at` |

- **Beat schedule** lives in `CELERY_BEAT_SCHEDULE` (UTC); `beat` only schedules messages, `worker` on `maintenance` executes them. The `purge_ingest_jobs` management command remains available manually.
- **Broker choice:** Redis DB 1 (separate from GEO index DB 0) is the default because Redis is already in Compose and needs no extra service; `CELERY_BROKER_URL` swaps to RabbitMQ with no code changes (the Redis-only `visibility_timeout` transport option is emitted only for `redis://`/`rediss://`/`sentinel://` URLs). Results are ignored (`CELERY_RESULT_BACKEND=None`, `CELERY_TASK_IGNORE_RESULT=True`); tasks are idempotent. Trade-offs:

| Broker | Pros | Cons / notes |
| --- | --- | --- |
| Redis 7 (default) | Already present; zero extra container; simple URL; sufficient for small/medium queues | Visibility timeout (3600 s here) controls redelivery of unacked tasks; persistence depends on Redis AOF (`appendonly yes` in Compose); memory-bound queues |
| RabbitMQ (env swap) | Native per-message acks/redelivery, routing, management UI, durable queues | Extra service to run/operate/monitor; not shipped in Compose; set `CELERY_BROKER_URL=amqp://user:pass@host:5672//` and redeploy web/worker/beat/relay |

- **Eager local/test mode:** `config.settings.local` defaults `CELERY_TASK_ALWAYS_EAGER=true` and `CELERY_TASK_EAGER_PROPAGATES=true` (matching `test.py`, which also uses a `memory://` broker). After the producer transaction closes, `schedule_outbox_dispatch()` runs one relay pass inline when eager; `.delay()` executes the task in-process, so uploads/registrations are fully applied before the HTTP response/manager call returns and no Redis or worker is needed. Inside the idempotency mixin's outer transaction, `defer_outbox_dispatch()` makes `schedule_outbox_dispatch()` (e.g. from `Shop.register`) only mark dispatch as requested; the eager relay runs after the outer atomic exits normally and is discarded on rollback (`deferred_dispatch.cancel()` for non-2xx responses), so a failed `complete()` never leaks Redis/GEO side effects. `schedule_outbox_dispatch()` wraps that eager pass in `try/except`: a secondary failure (e.g. DB blip) is logged as `outbox.eager_relay_failed` and returns `None`, leaving the already-committed domain row + outbox row pending instead of turning the request into a 500. `config.settings.production` forces `CELERY_TASK_ALWAYS_EAGER=false` (ignoring env); the relay process publishes committed rows. Tests patch `.delay`, pass explicit `now` timestamps and avoid brokers/network entirely.

### 6.5 Idempotency-Key flow (important writes)

```mermaid
sequenceDiagram
    autonumber
    participant C as Client (retry)
    participant V as Protected view (IdempotentWriteMixin)
    participant P as RequireAdmin / serializer
    participant DB as idempotency_records + domain tables
    participant H as Business handler
    C->>V: POST /prices/manual | /shops | /ingest/jobs/{id}/confirm + Idempotency-Key
    V->>P: initial() permissions, then validate body for fingerprint
    alt invalid key
        V-->>C: 422 validation_failed (field Idempotency-Key), no row
    else auth/validation failure
        V-->>C: 403/503/422, no idempotency row
    else key valid
        V->>V: fingerprint = sha256(method, scope, path, canonical validated body)
        V->>DB: BEGIN; claim(scope, key, request_hash, ttl, lock_timeout)
        alt new / stale-takeover / expired
            DB-->>V: ClaimResult(outcome=CLAIMED)
            V->>H: run handler (prices upsert / shop register / confirm)
            alt 2xx response
                V->>DB: complete(record, response_status, full envelope body); COMMIT
                V-->>C: 2xx envelope (no replay header)
            else exception or non-2xx returned
                V->>DB: ROLLBACK (claim + business writes undone)
                V-->>C: mapped error (key retryable)
            end
        else completed + same fingerprint
            DB-->>V: ClaimResult(outcome=REPLAY, record)
            V-->>C: stored status/envelope body + Idempotency-Replayed: true (handler not run)
        else different fingerprint
            DB-->>V: ClaimResult(outcome=CONFLICT)
            V-->>C: 409 idempotency_conflict (no writes)
        else fresh in_progress lease
            DB-->>V: ClaimResult(outcome=IN_PROGRESS)
            V-->>C: 409 idempotency_in_progress (no writes)
        end
    end
```

- **Deferred eager side effects:** `IdempotentWriteMixin` wraps claim/handler/complete in `defer_outbox_dispatch()`; handlers can call `schedule_outbox_dispatch()` (shop registration does) without dispatching inside the transaction. Normal non-idempotent POSTs and ingestion uploads call `schedule_outbox_dispatch()` directly after their own atomic block (synchronous eager behavior, not wrapped by the mixin).
- **Protected endpoints / scopes:** `POST /api/v1/prices/manual` → `prices.manual`; `POST /api/v1/shops` → `shops.create`; `POST /api/v1/ingest/jobs/{job_id}/confirm` → `ingest.confirm`. The header is honoured only on `POST`; other methods go through normal DRF handling (e.g. `PUT` with a bad body and a key returns 405, not 422). Scope is an operation name, not a raw path, so the same key is independent across operations; the request path is part of the fingerprint so the same key on two confirm jobs conflicts. Read-only endpoints and multipart uploads are not wrapped.
- **Stored row:** `IdempotencyRecord(scope, key, request_hash, status ∈ in_progress|completed, response_status, response_body, created_at, updated_at, expires_at)`; unique `(scope, key)`; response body is the full API envelope (no credentials). Enums: `IdempotencyStatus`, `IdempotencyScope`, `IdempotencyClaimOutcome`; `claim` returns `ClaimResult(record, outcome)`.
- **Rules:** only 2xx responses are stored; `complete()` must update exactly one in-progress row or the mixin raises and the outer transaction rolls back claim + business writes. Exceptions/validation errors roll back the row so the corrected request can reuse the key. Replay returns stored status/body with `Idempotency-Replayed: true` and runs no handler. Same key + different fingerprint → 409 `idempotency_conflict`; fresh in-progress row (within `IDEMPOTENCY_LOCK_TIMEOUT_SECONDS`=60) → 409 `idempotency_in_progress`; stale in-progress row with same fingerprint can be taken over; expired rows (`expires_at`, TTL `IDEMPOTENCY_TTL_HOURS`=24) are treated as absent on claim and removed hourly by beat. Auth/validation run before claiming, so 403/503/422 never create rows.
- **Extending to order/stock/payment-style APIs:** the table/mixin is intentionally generic. A future `orders.create` or `stock.adjust` endpoint sets its own `IdempotencyScope` value, returns its payload through `success(...)`, and the same claim/handler/complete transaction guarantees one order/stock mutation per key even if a downstream payment-gateway call times out and the client retries. **No such endpoints or external payment integration exist in this repository today.**

## 7. Optimizer and cost model

`services/optimizer.py` is pure: evaluated shop/product/price-like objects plus an injected `route(waypoints) -> RouteResult(km, source)` callable.

| `travel_mode` | Cost | Candidate radius |
| --- | --- | --- |
| `walking` | Rs 0/km | `min(radius_km, 1.5)` — cap 1.5 km |
| `motorbike` | Rs 4.5/km | requested radius (≤ 10 km) |
| `public_transport` | **Rs 20 flat** round trip | requested radius (≤ 10 km) |
| `car` | Rs 18/km | requested radius (≤ 10 km) |

Rates apply to the round-trip route (`origin → shop → origin`, or `origin → A → B → origin`). Default Haversine route = sum of great-circle legs × `1.35` (single stop: `haversine_km × 2 × 1.35`); public transport is flat Rs 20.00 regardless of km.

- **Rounding:** `money(v) = float(round(v, 2))` (NPR paisa) for line totals, subtotals, route km, travel, landed cost and savings.
- **Freshness:** `is_stale` when `verified_at` missing or older than `STALENESS_DAYS` (default 14) vs UTC now; each basket line carries it.
- **`results`:** eligible shops stocking every item with `in_stock=True`, sorted `(total_landed_cost_npr, shop_id)`. Each has shop card, lines, `item_subtotal`, `round_trip_km`, `travel_cost`, `total_landed_cost_npr`.
- **`partial_options`:** shops stocking at least one item but missing at least one; top 5 sorted `(missing_count, item_subtotal, shop_id)`; includes `missing_items`, `missing_count`, `item_subtotal`, `total_landed_cost_npr`; never mixed into `results`.
- **`best_split`:** only when `allow_split_stops=true`; all eligible pairs considered; each item goes to the cheaper unit price (tie → first shop); both stops must get a line; fields `stops`, `item_subtotal`, `total_km`, `travel_cost`, `total_landed_cost_npr`, `savings_npr`. `savings_npr = round(cheapest complete single total − split total, 2)` or `0.0` if no complete single exists. It is an arithmetic difference, not clamped: a split can be pricier than a complete single and still be returned.
- **`routing`** = `"osrm"` only if every route lookup came from OSRM, else `"haversine_fallback"`; **`count`** = `len(results)`.
- **Complexity:** S eligible shops, I items (1–100), P prices: line building `O(S×I + P)`; complete/partial routing `O(S)` calls; split pairs `O(S²)` × I = `O(S²×I)`. Pairs sort by `(subtotal, shop_a.id, shop_b.id)`; routing is skipped once `subtotal >= best_total` (travel non-negative). Worst case can call routing `O(S²)` times when every subtotal is below best; this port calls routing sequentially with one `httpx.Client` per request — no concurrency or fixed call-count cap. Default Haversine makes every call pure CPU work.

## 8. Search and geo design

- **Scoring:** `normalize` = NFKD + casefold + collapse whitespace/hyphens/ underscores; `similarity` = 1.0 exact, 0.95 query-in-candidate, 0.9 candidate-in-query, else `SequenceMatcher.ratio()`; `product_score` = max over `name_en`, `name_ne`, `brand`, aliases; floor `0.25`; sort `(-score, name_en)`; cap `limit`. `search_ranked` overfetches `limit × 3`.
- **Prefix-first Postgres:** `search_candidates` builds a safe prefix tsquery from up to 8 word/Devanagari tokens (`token:*` joined by `&`), queries `search_tsv @@ to_tsquery('simple', %s)` via GIN; only on zero rows runs the pg_trgm `%` union over `name_en`, `name_ne`, `kambhaau_alias_text(aliases)` (`pg_trgm.similarity_threshold=0.25`), ordered by `ts_rank(...)` then `name_en`. SQLite scans `name_en` order keeping `product_score >= 0.25`.
- **Meilisearch (optional):** `SEARCH_BACKEND=meilisearch`; `_meili_candidates` returns unsaved product objects, then Python scoring still applies. Readiness is probed per worker (`GET /indexes/canonical_products`, cached 30 s); any missing index/error/not-ready falls back to Postgres. `rebuild_read_indexes` reads up to 50,000 products from primary ordered `name_en`, creates/configures the index, batches 1000 docs and waits for tasks; entrypoint runs it once per container and logs failures without blocking startup. Parent benchmark: 13–17% faster but adds a stateful service, so Postgres stays default.
- **Redis GEO (optional):** `GEO_BACKEND=redis`; derived GEO set + per-shop metadata hashes. `Shop.objects.register` writes the shop and a `shop.registered` outbox row in one transaction; the relay dispatches `sync_shop_geo` to the `indexing` queue and the worker calls `add_shop` (idempotent `GEOADD`/`HSET`; Redis failures logged, non-fatal; missing/inactive shops skipped; local/test eager mode runs it inline right after the transaction). `rebuild_read_indexes` reloads active shops from primary via `Shop.objects.rebuild_geo_index()`. `ShopQuerySet.nearby` issues `GEOSEARCH key FROMLONLAT lng lat BYRADIUS r km WITHCOORD WITHDIST ASC`, sorts hits `(distance_km, id)`, falls back to PostGIS on any error or empty result. Parent benchmark at 30 shops: Redis GEO was slower end-to-end (`/shops/nearby` 565 → 473 RPS, p95 206 → 254 ms) due to the extra round trip — kept opt-in for large catalogs.
- **Vector schema:** `search_embedding VECTOR(768)` + HNSW cosine index exist for a future embedding phase; current ingestion matching hashes in Python and current search never queries the vector column.
- **Geo + deferred prices:** `ST_DWithin`/`ST_Distance` on `shops.location` (GIST); search with coordinates finds nearby shop IDs first, then queries prices only for final scored page × nearby shops via `available().for_shops().for_products().lowest_per_product()` (`MIN`).

## 9. Read replica and consistency

```mermaid
flowchart LR
    subgraph App["Django web (production settings)"]
        W["Writes: POST /shops, /prices/manual,<br/>ingest confirm, trust bump"]
        R["Discovery reads: search · nearby · basket<br/>CanonicalProduct · Shop · ShopPrice · PriceHistory"]
        M["migrations · seed_staples · rebuild_read_indexes"]
    end
    P[("postgres-primary<br/>writes + migrations")]
    S[("postgres-replica<br/>physical standby, read-only")]
    W -->|"db_for_write = default"| P
    R -->|"db_for_read = replica (when configured)"| S
    S -.->|"WAL streaming, asynchronous"| P
    R -.->|"OperationalError / InterfaceError:<br/>retry once on default (warning logged)"| P
    M -->|"allow_migrate only default"| P
```

- **Wiring:** the `replica` alias exists only when `POSTGRES_REPLICA_HOST` is set. `production` installs `PrimaryReplicaRouter` only if that alias exists; `local` strips replica aliases and never installs the router; `test` is always SQLite single-DB; `integration` mirrors production when env is set.
- **Router:** `db_for_write` → `default`; `allow_migrate` → `default` only; `db_for_read` → explicit `using` hint, then loaded instance's `_state.db`, then `replica` for `CanonicalProduct`, `Shop`, `ShopPrice`, `PriceHistory`, else `default` (`User`, `IngestionJob`, `OutboxEvent`, `IdempotencyRecord`, contenttypes stay primary). Outbox status/claim writes and idempotency rows always go to the primary; worker `sync_shop_geo` and ingestion processing read/write primary explicitly.
- **Fallback:** `execute_or_fallback()`/`_run_on_alias()` catch only `OperationalError`/`InterfaceError`, log WARNING, retry once on primary; errors already on `default` and programming errors propagate. Write helpers use `_write_db()` and ignore chained `.using("replica")`.
- **Compose standby:** `replica-entrypoint.sh` waits for primary, creates 0600 `PGPASSFILE`, and on empty `PGDATA` runs `pg_basebackup -R --checkpoint=fast` once (cleans partial data on failure); primary init creates `replicator` role and appends `host replication <user> all scram-sha-256` to `pg_hba.conf`. Primary runs `wal_level=replica`, `max_wal_senders=5`, `max_replication_slots=5`, `hot_standby=on`. Extensions/schema replicate physically; migrations run only on primary.
- **Async semantics:** neither `synchronous_commit` nor `synchronous_standby_names` is set, so writes never wait on the standby and a slow/down replica cannot stall commits. Discovery reads may briefly miss a just-written price; use `.using("default")` for read-after-write. Requiring sync standby would need `synchronous_standby_names` + `synchronous_commit`, at the cost of blocking/failing writes when no sync standby is connected. **No physical replication slot** is created: WAL is not retained for an offline standby; rebuild from fresh `pg_basebackup` if segments recycle.
- **Separate/managed standby:** only `POSTGRES_REPLICA_*` env changes; code is identical. Colocated standby is **not HA** and **not a backup**; PgBouncer/ Patroni promotion is future work. In the read-only perf run primary averaged ~0.02 cores, replica ~1.4 cores, and standby `pg_stat_activity` showed `ST_DWithin`/`to_tsquery` reads (no concurrent writes).

## 10. Concurrency, integrity and idempotency

- **Outbox claim concurrency:** `claim_batch` selects due, pending, unclaimed-or-expired rows ordered `(available_at, created_at, id)`; PostgreSQL locks with `SKIP LOCKED` in a short transaction, SQLite uses guarded per-row updates. A relay crash after claim is recovered by another relay after `OUTBOX_CLAIM_TIMEOUT_SECONDS`; `mark_published`/`mark_attempt_failed` are guarded updates on pending rows; `mark_attempt_failed` increments attempts optimistically (`attempts=old`) so racing recorders cannot double-count. At-least-once delivery is assumed by idempotent handlers.
- **Idempotency-Key layer (stripe-style):** `IdempotencyRecord` unique `(scope, key)` serialises concurrent claims; `claim` returns a typed `ClaimResult(record, IdempotencyClaimOutcome)` (`CLAIMED`, `REPLAY`, `CONFLICT`, `IN_PROGRESS`). The idempotency insert uses a nested savepoint to catch unique `IntegrityError`; claim, handler and `complete` commit in one primary transaction, so exceptions/non-2xx roll the record back and only 2xx envelopes are stored; `complete()` must update exactly one in-progress row or a `RuntimeError` rolls the transaction back (guarding stale-takeover races). Only `POST` requests engage the header. Completed replay returns the stored status/body with `Idempotency-Replayed: true` without executing the handler; different fingerprint → 409 `idempotency_conflict`; fresh in-progress lease (< `IDEMPOTENCY_LOCK_TIMEOUT_SECONDS`=60) → 409 `idempotency_in_progress`; stale lease with same fingerprint is taken over via guarded update; expired rows (`IDEMPOTENCY_TTL_HOURS`=24) are replaced on claim and purged hourly. Auth (403/503) and body validation (422) run before claiming. Protected endpoints: `prices.manual`, `shops.create`, `ingest.confirm`; read-only endpoints and multipart uploads are not wrapped.
- **Once-only confirm:** `confirm_job` runs in one `transaction.atomic` on the write DB with `select_for_update()` on the job row. A second sequential or lock-waiting confirm sees `committed_at` set and returns the job unchanged with zero writes. The final job update is guarded by `committed_at IS NULL` and must touch exactly one row; a loser on a non-locking backend re-fetches, and if committed flags rollback of its duplicate writes and returns the committed job, otherwise raises and rolls back. Parallel confirms cannot double-write history or double-bump trust.
- **Atomic price + history:** `bulk_upsert_with_history` does `update_or_create` per entry plus `bulk_create` of `PriceHistory` inside `transaction.atomic(using=write_db)` on primary. `in_stock` is set only on insert; updates refresh price/source/submitter/confidence/`verified_at`; every entry appends history with the same timestamp.
- **Confirm composition:** price/history upsert + non-demo submitter trust bump (`F("trust_score") + 1`) + guarded job update (`status="completed"`, `committed_at`/`completed_at=now`, resolved items persisted, shop recorded) commit together. Internal demo submitter (`phone 0000000000`) is stored as `submitted_by=NULL` and skipped for trust.
- **Seeding:** `seed_staples` upserts products, shops, prices in one primary transaction; re-running converges to stable UUIDv7 IDs/prices.
- **DB invariants:** unique phone, unique `(shop, product)`, positive price/unit checks, enum checks, confidence bounds, lat/lng bounds, foreign keys, PostgreSQL `location NOT NULL`. App pre-validation gives field-level 422s and validates every resolved canonical product before writes; escaping `IntegrityError` becomes generic 422 without SQL details.
- **No transaction across network routing:** basket DB reads finish before the pure optimizer (and optional OSRM calls) run; outbox dispatch happens after commit and outside any transaction; idempotency transactions wrap only DB handler work (no broker/network call inside); ingestion transactions contain only DB work.
- **Atomic producer writes:** ingestion (`IngestionJob` + `ingestion.requested` outbox row) and shop registration (`Shop` + `shop.registered` outbox row) each commit in one transaction, so a failure inserting the outbox row rolls back the domain row (verified by test).

## 11. Security and privacy

- **Trust boundaries:** public read endpoints (`/health`, search, nearby, basket optimize) are unauthenticated; ingestion uploads are unauthenticated with an internal demo submitter; write/confirm endpoints use the `X-Admin-Token` gate. No OTP/user auth yet.
- **Admin gate (`RequireAdmin`):** fail-closed on every request: unset `ADMIN_TOKEN` + `ALLOW_INSECURE_DEV=false` → **503**; token set → missing or wrong `X-Admin-Token` → **403** via `secrets.compare_digest` over UTF-8 bytes; unset + explicit `ALLOW_INSECURE_DEV=true` (local dev) → allowed. Applied to `POST /shops`, `POST /prices/manual`, and `POST /ingest/jobs/{id}/confirm`.
- **Production fail-fast:** `production.py` forces `DEBUG=False` and `ALLOW_INSECURE_DEV=False`; requires `DJANGO_SECRET_KEY` ≥ 32 chars and `ADMIN_TOKEN` ≥ 16 chars, rejecting placeholder markers (`change-me`, `dev-only`, `example`, `insecure`, `todo`, …); requires non-empty `DJANGO_ALLOWED_HOSTS` without `*`; enables `SECURE_SSL_REDIRECT` by default, HSTS 31536000 s with subdomains/preload, secure session/CSRF cookies, `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options: DENY`; trusts `X-Forwarded-Proto: https` from Caddy. `local.py` fails closed unless `DJANGO_SECRET_KEY` or explicit `ALLOW_INSECURE_DEV=true`.
- **CORS:** explicit `CORS_ORIGINS` (default localhost dev origins), methods `GET, POST, OPTIONS`, headers `Content-Type`, `X-Admin-Token`, `Idempotency-Key`, exposed header `Idempotency-Replayed` (`CORS_EXPOSE_HEADERS`), credentials off. DRF has no authentication classes and defaults to `AllowAny`.
- **Upload boundary:** pre-parse `Content-Length` middleware + MIME allowlists + per-file size cap + request memory cap; accepted raw bytes stay in memory. Chunked JSON/form bodies over `DATA_UPLOAD_MAX_MEMORY_SIZE` get 413 (`handler400`); chunked multipart without `Content-Length` is parsed empty by Django 5.2 and returns 422 missing file (no spool/413).
- **Privacy:** raw upload bytes are never persisted or written to disk by the app. The request decodes the deterministic extractor in memory and stages candidates in `pending_input_json` using only the known flat schema: strings are redacted, scalar `str/int/float/bool/None` values kept (finite floats only; non-finite JSON numbers become the JSON-safe `"NaN"` sentinel for the worker to reject), and nested lists/dicts plus unknown keys are dropped with no trace of their keys/values (column never exposed by the API; cleared by the worker; the worker then rejects the incomplete item if a required scalar was dropped). The worker redacts again before storing final redacted item dicts in `raw_extracted_json`. `privacy.py` redacts email-like → `[EMAIL_REDACTED]`, card-like 13–19 digits → `[NUMBER_REDACTED]`, phone (`+977` optional, 9xxxxxxxxx) → `[PHONE_REDACTED]`, 9-digit PAN → `[PAN_REDACTED]`, applied to `raw_name`, `normalized_name`, `brand`. Client confidence is ignored.
- **Idempotency/outbox data:** `idempotency_records` stores the client key (a retry token, not a credential), SHA-256 fingerprint and the full response envelope for protected writes; `outbox_events` stores only IDs/payloads (`{"job_id"}`, `{"shop_id"}`), never upload bytes or PII. Admin/validation failures create no idempotency row; the admin gate runs before replay, so a valid key cannot bypass auth. Idempotency keys are validated against `[A-Za-z0-9._:-]{1,255}` and stored as opaque strings; logs record event/task IDs, exception type names and counts, not payload secrets.
- **Job capability IDs:** `GET /api/v1/ingest/jobs/{job_id}` has no auth; anyone holding the UUID can read it (capability-style identifier). Confirm requires admin gate. Real user auth is future work.
- **Secrets/deploy:** no real secrets committed; `.env`/`.env.*` gitignored and examples contain CHANGE-ME placeholders rejected by production. Deploy uses GitHub secrets, pinned `known_hosts` + temporary key cleanup; replication password travels via 0600 `PGPASSFILE`/`\getenv`, not argv. Error envelopes hide SQL/stack traces; `DEBUG=False`.
- **SQL safety:** ORM + psycopg-parameterized raw SQL (`%s`) for search/PostGIS; `prefix_tsquery` builds tsquery only from tokenized text and still binds it.
- **Known gaps:** no rate limiting/throttling, no user auth; no automated dependency vulnerability scan or lockfile yet (requirements are range-pinned). These are roadmap items.

## 12. Performance and capacity

Measured on a shared 8-logical-CPU developer host (11.4 GiB RAM, Docker 29.7.2, Compose v5.5.0, k6 v2.4.0): 4 web containers × 3 Gunicorn sync workers, Caddy round-robin, PostgreSQL 16 primary + streaming replica, 150 seeded products / 10 shops, default Postgres search/geo backends, mixed discovery + basket workload. The harness was run locally and is not distributed in this repository; raw tables, method and CPU probes are in [`performance.md`](performance.md). **The measurement predates the worker/beat/relay services and async ingestion**; with the current default Compose stack those three containers also run (idle on a discovery-only workload except scheduled maintenance), so treat the numbers as indicative and re-benchmark before sizing the new services.

| Scenario | Result |
| --- | --- |
| Target 250 req/s (20 s) | 250.0 req/s achieved, 0% failed, 0 dropped, p50 6.6 ms, p95 16.6 ms, p99 23.8 ms |
| **Max sustainable step: target 500 req/s** | **496.1 req/s achieved, 0% failed, 0 dropped, p50 20.3 ms, p95 211.3 ms, p99 312.9 ms** |
| **First saturated step: target 750 req/s** | **480.3 req/s achieved, 0% failed, 4,272 dropped, p50 1,080.0 ms, p95 3,167.3 ms, p99 3,337.8 ms** |
| Targets 1000–1500 req/s | Throughput plateau 478.1–482.4 req/s, p95 3.65–4.07 s, 0 failures; dropped iterations rise |
| Sampled rerun (`COLLECT_STATS=1`, 250/500/750) | Same ~496 req/s ceiling (500: 496.2 req/s, 11 dropped, p95 365.2 ms, p99 648.9 ms) due to `docker stats` sampling overhead on the shared host |
| Per-endpoint at target 500 (p95 / p99) | health 196.7/254.5 ms; search_cached 185.2/292.0; search_unique 210.6/306.7; search_geo 228.8/333.7; shops_nearby 203.4/300.1; basket_optimize 220.2/330.6 |
| Container CPU at 500 / 750 target (100% = 1 core) | web ~0.81–0.88 core each (total ~3.35–3.40 cores); `postgres-replica` ~1.39–1.41 cores (hottest single container); Caddy ~0.5–0.6; primary ~0.02; Redis ~0.02 |
| Host CPU / load1 | 91.7% busy at 500, 94.9% at 750 (max interval 99.4–99.8%); load1 avg 8.11/13.01, max 9.26/15.13 |
| Memory / swap | 7.7–8.0 GiB used of 11.4 GiB; 3.1–3.6 GiB available; swap flat at 0.27 GiB baseline; no OOM/restarts |
| Bottleneck | **CPU-bound at host level, not memory**: project containers ~5.3–5.4 cores + k6/unrelated host work ~2.0–2.3 cores; all 8 CPUs saturate; no container CPU/memory limits configured |

- **Concurrency & saturation:** 12 sync Gunicorn workers (4 × 3) cap concurrent request handling; once host CPUs saturate, requests queue and p95 climbs sharply above the 500 target. Web containers hit no CPU quota and averaged under one core each; the read replica was the hottest single container.
- **Optimizations that got here:** prefix-first `search_tsv` GIN lookup with trigram fallback only on miss; trigram GIN indexes for `name_en`, `name_ne`, aliases; deferred price enrichment scoped to final page × candidate shops; partial covering price index; 15 s per-worker cache; replica routing for discovery reads; `psycopg[binary,pool]` per-alias pools with `CONN_HEALTH_CHECKS`, `CONN_MAX_AGE=0` when pooling (Django's psycopg pool rejects persistent connections) and `CONN_MAX_AGE` honoured without pooling; Haversine default with zero external calls and OSRM opt-in with timeout + fallback. Earlier parent-project 20k-product benchmark figures (search trigram branch ~161 ms → ~32 ms, 600k-row price lookup 118 ms → ~22 ms, cache repeated query 61 → 928 RPS) belong to that separate benchmark, not current-repo measurements.
- **Scaling levers:** move k6/unrelated work off the host (~2–3 cores free); add CPU; more web containers/workers (watch pools × `max_connections`); tune replica SQL/indexes; add read replicas; PgBouncer later; Meili/Redis GEO stay opt-in trade-offs. Single primary, no connection proxy by design.
- Per-container CPU/memory breakdown, host probes, caveats and methodology: [`performance.md`](performance.md).

## 13. Testing strategy

Current evidence: `.venv/bin/python -m pytest -q` → **253 passed, 7 skipped** (260 collected). Default `config.settings.test` uses in-memory SQLite, real rows from factories in `tests/conftest.py`, DRF `APIClient` contract tests (all responses asserted through envelope helpers), fake Redis GEO/Meili clients, a closed-loopback OSRM path, an autouse cache reset, and Celery in eager mode with `memory://` broker and patched outbox dispatch. No external services or network are needed.

| Test file | Collected | Focus |
| --- | ---: | --- |
| `tests/test_ingest.py` | 29 | Upload guards, redaction, staged async flow (eager), DB persistence/fresh-worker reads, fail-closed confirm, shop rules, trust bump, commit-once/replay/loser paths, retention |
| `tests/test_settings.py` | 31 | Settings split, DB builder/pool defaults, placeholder rejection, production fail-fast; Celery/outbox/idempotency env defaults, RabbitMQ swap, eager pinning, production forces eager off |
| `tests/test_managers.py` | 24 | QuerySet chaining/ordering/annotations, upsert + history atomicity, Redis/Meili branches with fakes, replica fallback |
| `tests/test_api.py` | 27 | Endpoint shapes/envelope key order, one-envelope smoke across endpoints, validation/error envelopes, cache, basket API, admin gate, upload 413/MIME/body-cap, CORS preflight + exposed `Idempotency-Replayed` |
| `tests/test_outbox.py` | 16 | Dedupe enqueue incl. unique-conflict savepoint inside an outer transaction, claim/lease/timeout ordering, publish marks, backoff/dead-letter, relay retry/isolation, `publish_outbox` single-pass/loop/signal stop, terminal-timestamp outbox purge task |
| `tests/test_tasks.py` | 25 | Async upload staging → relay → worker, duplicate no-op, invalid input failure, eager relay failure isolation, flat-schema staging sanitization, non-finite JSON staging/worker failure (NaN/±Infinity), transient retries, crash-processing rerun, geo sync task, purge tasks, Celery routes/beat/config sanity |
| `tests/test_idempotency.py` | 28 | Replay (full envelope byte-equivalent), conflict/in-progress/stale takeover, key validation, non-POST 405, incomplete-complete rollback (no GEO side effects), deferred GEO dispatch after outer commit, rollback on exception/validation, auth failures, scope isolation, confirm path binding, purge task, manager semantics |
| `tests/test_optimizer.py` | 22 | Travel rates, walking cap, Haversine, staleness, ranking/partials/splits, pruning, OSRM fallback/client reuse |
| `tests/test_routers.py` | 19 | Router read/write/migrate/hint/relation rules (parameterized) |
| `tests/test_services.py` | 10 | Bilingual aliases/scoring, UUIDv7, matcher threshold, PII redaction, table names, cache TTL |
| `tests/test_meili.py` / `tests/test_geo.py` | 6 / 6 | Meili client/readiness/fallback; Redis GEOSEARCH syntax, ordering, failures |
| `tests/test_seed.py` / `tests/test_purge_ingest_jobs.py` | 5 / 5 | Deterministic seed, `--dry-run`, idempotency; retention windows incl. stuck-processing window |
| `tests/integration/test_postgres.py` | 6 | Opt-in real PG: schema objects/constraints/indexes/trigger, alias helper, prefix+trigram search, PostGIS nearby, basket, seed counts |
| `tests/integration/test_replica.py` | 1 | Opt-in streaming standby: `pg_stat_replication`, replica-routed reads, primary-only writes |

**Opt-in PostgreSQL integration tests** are gated by `POSTGRES_HOST` or `INTEGRATION_DB=1` plus `DJANGO_SETTINGS_MODULE=config.settings.integration`; the 7 tests in `tests/integration/` are skipped in the default run and are not run by CI. They are the only tests exercising real PostGIS/pg_trgm/pgvector SQL, generated `search_tsv`, the location trigger and streaming replication (the replica test additionally needs `POSTGRES_REPLICA_HOST` and `django_db(transaction=True)` so writes commit and reach the standby). README documents split commands (`-m "integration and not replica"` and `-m replica`) against the Compose stack; they were not executed against a live database in this pass.

**Not verified here:** live PostgreSQL integration runs; live Redis broker, Celery worker/beat/relay containers or RabbitMQ (outbox/task/idempotency behavior was verified with deterministic tests, eager mode and patched dispatch only); GitHub workflows executed on a remote repository (authored and locally validated; not yet exercised by a push) or an actual deploy/SSH; frontend/UI behavior; real Meili/Redis/OSRM/AI providers beyond fakes; long soak tests beyond the 20 s perf steps.

## 14. Key design decisions and trade-offs

| Decision | Alternatives | Why |
| --- | --- | --- |
| Django 5.2 + DRF monolith, sync Gunicorn | FastAPI/async services, microservices | Django house style; one deployable; sync ORM matches sync workers; simple transactions; no cross-service sagas |
| Custom QuerySets/Managers, **no repository layer** | Repository classes / ORM wrapped in service layer | Idiomatic Django chains (`Shop.objects.active().nearby(...)`); one data-access home; avoids extra abstraction over querysets |
| UUIDv7 PKs | Bigint, UUIDv4 | Time-ordered, globally unique, safe to expose; `pg_uuidv7` DB defaults + `uuid-utils` app generation, portable to SQLite tests |
| Physical async streaming replica | Sync replication, logical replication | Offloads discovery reads without making writes wait; physical WAL copies extensions/schema; async lag acceptable with fallback + `.using("default")` escape hatch |
| PostGIS `GEOGRAPHY` + GIST default | Redis GEO default, app-only Haversine | Correct indexed radius queries in the authoritative store; Redis GEO was slower at 30 shops end-to-end and remains opt-in |
| Prefix FTS first, trigram fallback only on miss; Meili opt-in | Meili default, trigram-only | GIN `search_tsv` cheap for normal autocomplete; trigram covers typos; Meili adds a stateful service for 13–17% parent-benchmark gain |
| Transactional outbox + Celery workers (Redis default, AMQP env swap) | Inline processing, dual-write publish, DB-polling workers only | Domain write + event commit atomically; no dual-write gap; relay dispatches outside the transaction; retries/backoff/dead-letter + at-least-once idempotent handlers; Redis DB 1 already present, RabbitMQ via URL without code changes; local/test eager keeps zero-infra dev/tests. Cost: three extra Compose containers and eventual consistency for ingestion/GEO sync |
| Deterministic extractor decode in request + redacted staging, validation/matching in worker | Persist raw bytes/temp files; enqueue raw payload in broker | Raw bytes never persisted; only redacted candidate dicts staged transiently (`pending_input_json`); validation/matching/retries in worker; limits: live ASR/OCR would need private upload storage |
| `Idempotency-Key` replay table + DRF mixin | Rely only on `committed_at` / natural keys; Redis-only keys | Generic primitive for retries across protected writes and future order/stock/payment-style operations; row + business writes commit atomically, 2xx envelope replay, 409 conflict/in-progress, TTL purge; DB-backed, no extra service; not applied to read-only or multipart endpoints |
| Uniform API envelope (`success/data/error/meta`) | Keep flat payloads and error-only wrapper | One client parsing shape for success and every error family; payloads unchanged under `data`; explicit `/health` plain exception; breaking 0.x shape change |
| Typed enums + frozen result dataclasses for outbox/idempotency APIs | Bare string outcomes and raw dicts | Compile-time-ish clarity/reviewability; persisted values stay identical; `StrEnum` values and `RelayCounts`/`AttemptResult`/`ClaimResult` avoid scattered literals |
| PostgreSQL-only raw SQL in vendor-guarded migration | Native fields, separate PG-only schema | Keeps SQLite tests migrating cleanly while preserving GIN/trgm/GIST/HNSW/INCLUDE/trigger; migrations only on primary, replica via WAL |
| Explicit settings package (`base/local/test/production/integration`) | Single file with env conditionals | Fail-fast production validation, deterministic tests, explicit dev opt-in, SQLite option, integration wiring; env behavior isolated |
| DRF serializers mapped to 422 | Original Pydantic / DRF default 400 | Preserves contract: validation/parse → 422 `validation_failed` with field details; contract tests pin it |
| `X-Admin-Token` operator gate | Phone/OTP auth now | MVP: fail-closed token gate on writes/confirm; ingestion uses internal demo submitter; real auth/OTP is roadmap |
| In-process 15 s search cache | No cache / Redis cache | Removes repeated popular-query DB work with no extra service; per-worker staleness ≤ TTL; tests pin TTL=0 |
| psycopg pool + `CONN_MAX_AGE=0` with pooling | Persistent connections / no pool | Django's psycopg pool rejects `CONN_MAX_AGE > 0`; pool keeps connections alive with health checks; `requirements.txt` has `psycopg[binary,pool]` |
| python-semantic-release v9 | JS `release-it`, manual tags | Stays in Python tooling; Conventional Commit semver → version/changelog/tag/GitHub Release; `--noop` local preview |

## 15. Repository layout and roadmap

```text
kambhaau-django/
├── api/                 # views, serializers, responses envelope, permissions, middleware, exceptions, urls
├── catalog/             # models, managers, ids, seed, migrations, management commands
├── outbox/              # OutboxEvent model/manager/enums, relay, publish_outbox command, migration
├── idempotency/         # IdempotencyRecord model/manager/enums, IdempotentWriteMixin, exceptions, migration
├── config/              # settings/ package, celery.py, routers, urls, wsgi, asgi
├── services/            # optimizer, search/cache, matcher, privacy, ingest, job_store, clients, maintenance, tasks
├── tests/               # 253 unit/functional tests + tests/integration/ (7 opt-in PG tests)
├── docs/                # architecture, api-contract, deployment, performance
├── ops/                 # api entrypoint, postgres Dockerfile/init/replica entrypoint
├── scripts/             # deploy.sh, server-bootstrap.sh
├── Dockerfile           # Python 3.12 slim, non-root app, Gunicorn/Celery image, HEALTHCHECK
├── docker-compose.yml   # primary, redis, web, worker, beat, relay, profile replica, profile caddy
├── Caddyfile            # optional HTTPS ingress config
├── requirements.txt / requirements-dev.txt  # runtime / runtime + tests + release tooling
├── pyproject.toml       # pytest + python-semantic-release config
├── .env.example / .env.production.example   # placeholders only; real .env ignored
└── .github/workflows/   # ci.yml, deploy.yml, release.yml
```

**Roadmap:** real phone/OTP auth and per-user authorization; live Gemini/Whisper adapters behind the worker pipeline (with private upload storage) and optional ASR/OCR provider retries; managed RabbitMQ/HA broker option, outbox backlog/age metrics and alerts, outbox relay/worker autoscaling; idempotency wrappers for future order/stock/payment-style endpoints once those exist; Redis-backed rate-limit state; PgBouncer/Patroni-style failover/promotion and multiple lag-aware read replicas; performance work (move loadgen off host, re-benchmark with worker/beat/relay, tune replica SQL/indexes, precomputed nearby-price materialization, numeric lat/lng bounding-box prefilter, split-pair capping, vector search using the existing `VECTOR(768)` + HNSW schema); operational hardening (dependency scanning/lockfile, throttling, richer metrics/tracing, more live integration/perf coverage); API versioning/deprecation policy and an OpenAPI export if clients need it. Frontend/PWA stays out of scope.

## 16. Glossary

- **Landed cost** — item subtotal + round-trip travel in NPR, rounded to paisa (2dp); exposed as `total_landed_cost_npr`.
- **Canonical product** — master catalog item (`canonical_products`) with bilingual names, aliases, unit size/type; prices point to it.
- **Stale price** — `verified_at` missing or older than `STALENESS_DAYS` (default 14); exposed as `is_stale` on basket lines.
- **Partial option** — shop stocking only some requested items; capped at five, never mixed into `results`.
- **Best split** — cheapest two-shop tour covering every item, each item to cheaper stop, with `savings_npr` vs cheapest complete single shop (or 0.0).
- **`needs_review`** — ingestion job state after successful extraction; items may be pre-suggested but prices are uncommitted.
- **`committed_at`** — timestamp set once when confirmation commits prices, history and trust; its presence makes replay return the job unchanged.
- **Outbox event** — row in `outbox_events` written in the same DB transaction as a domain change, later claimed by the relay and dispatched as a Celery task.
- **Relay** — `publish_outbox` process/command (or local/test eager pass) that claims due outbox rows, dispatches tasks outside any transaction, marks published or records failure/backoff/dead-letter.
- **At-least-once / dead-letter** — outbox/Celery may deliver a task more than once (handlers are idempotent); after `OUTBOX_MAX_ATTEMPTS` failed dispatches an outbox row gets `failed_at` and is no longer retried.
- **Idempotency-Key** — optional client retry token on important writes; an operation-scoped record stores the request fingerprint + 2xx response envelope, replays it with `Idempotency-Replayed: true`, or conflicts (409) on a different request/in-progress lease.
- **Uniform envelope** — `{"success", "data", "error", "meta"}` wrapper used by every `/api/v1/*` response; `/health` stays plain.
- **UUIDv7** — time-ordered UUID v7 used for every primary key.
- **Replica** — PostgreSQL physical streaming standby (`pg_basebackup -R`) that serves discovery reads when configured; writes, migrations, outbox and idempotency stay primary.
- **Prefix-first search** — `search_tsv` GIN lookup via `to_tsquery('simple', token:*)`; pg_trgm `%` fallback only on zero rows.
- **Admin gate (`RequireAdmin`)** — fail-closed `X-Admin-Token` check on write and confirm endpoints: 503 unset outside explicit dev mode, 403 mismatch.
