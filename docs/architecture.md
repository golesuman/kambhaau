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
- **Privacy-first ingestion**: deterministic extraction, PII redaction, raw bytes held only in request memory, once-only confirm.
- **Optional read scaling**: catalog discovery reads can use an async streaming replica; writes and migrations stay on the primary.
- **Fail-closed settings, pre-parse upload caps, parameterized SQL, DB-enforced invariants**, and deterministic tests with no external services.

**Scope guardrails / non-goals:** no checkout, payments, POS, tax invoices, fiscal numbering, IRD/CBMS e-billing, delivery logistics, or frontend/PWA; no user auth/OTP yet (writes/confirm use the `X-Admin-Token` gate; ingestion uses an internal demo submitter); no live AI adapters (`GEMINI_API_KEY` / `OPENAI_API_KEY` are reserved env knobs; the shipped extractor is deterministic JSON/transcript parsing); Redis GEO/Meilisearch/OSRM are optional and fallback-protected; PgBouncer/Patroni and multi-primary are out of scope.

## 2. System context

```mermaid
flowchart LR
    subgraph Clients
        Shopper["Shopper / merchant client / curl"]
    end
    subgraph Edge["Ingress (optional profile: caddy)"]
        Caddy["Caddy 2<br/>TLS when CADDY_DOMAIN is public<br/>/health and /api/*"]
    end
    Web["Django 5.2 + DRF on Gunicorn :8000<br/>api · services · catalog · config"]
    PG[("PostgreSQL 16 primary<br/>PostGIS · pg_trgm · pgvector<br/>pg_uuidv7 · uuid-ossp")]
    Replica[("PostgreSQL streaming replica<br/>optional profile: replica")]
    Redis[("Redis 7<br/>optional GEO read index")]
    Meili[("Meilisearch<br/>optional search index")]
    OSRM[("OSRM<br/>optional routing")]
    AI["Gemini / OpenAI<br/>keys reserved; no live adapters"]

    Shopper -->|HTTPS or loopback HTTP| Caddy
    Shopper -.->|direct web port 8000 in Compose demo| Web
    Caddy -->|reverse_proxy web:8000| Web
    Web -->|reads and writes via primary pool| PG
    PG -.->|async WAL streaming| Replica
    Web -.->|discovery reads via router| Replica
    Web -.->|GEO_BACKEND=redis| Redis
    Web -.->|SEARCH_BACKEND=meilisearch| Meili
    Web -.->|ROUTING_PROVIDER=osrm| OSRM
    Web -.->|future adapters| AI
```

| Dependency | Role / default | Failure behavior |
| --- | --- | --- |
| PostgreSQL 16 + extensions | Authoritative store and search/geo engine; required | API cannot serve data without it |
| Streaming replica | Optional (`replica` profile / `POSTGRES_REPLICA_HOST`); discovery reads | Read querysets retry once on primary on `OperationalError`/`InterfaceError` |
| Redis 7 | Present in Compose; GEO index only when `GEO_BACKEND=redis` | Errors/empty hits fall back to PostGIS |
| Meilisearch | Off (`SEARCH_BACKEND=postgres`) | Lazy probe/query errors fall back to Postgres |
| OSRM | Off (`ROUTING_PROVIDER=haversine`) | Per-call timeout, then Haversine × 1.35 |
| Gemini / OpenAI | Keys empty; adapters not implemented | Not required for startup or tests |

## 3. Container and deployment view

```mermaid
flowchart TD
    subgraph Compose["Docker Compose stack (single VPS, bridge network)"]
        subgraph Core["core services (always on)"]
            Web["web: kambhaau/web:local<br/>non-root app, Gunicorn :8000<br/>127.0.0.1:8000"]
            PG[("postgres-primary<br/>postgres_data<br/>127.0.0.1:5432")]
            Redis[("redis:7-alpine, appendonly<br/>redis_data<br/>127.0.0.1:6379")]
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
    Web -->|"SQL via psycopg pool"| PG
    PG -.->|"WAL streaming; pg_basebackup -R"| Rep
    Web -.->|"replica alias reads when configured"| Rep
    Web -.->|"optional GEO read index"| Redis
```

| Service | Image / build | Ports / volumes | Notes |
| --- | --- | --- | --- |
| `web` | `Dockerfile`: Python 3.12 slim, non-root `app` | `127.0.0.1:${WEB_HOST_PORT:-8000}:8000`; no volume | Entrypoint runs `migrate` + best-effort `rebuild_read_indexes`, then Gunicorn `config.wsgi:application`, `${GUNICORN_WORKERS:-3}` sync workers, timeout 60 |
| `postgres-primary` | `ops/postgres`: PG16 + PostGIS + pg_trgm + pgvector + pg_uuidv7 + uuid-ossp | `127.0.0.1:${POSTGRES_HOST_PORT:-5432}:5432`; `postgres_data` | `wal_level=replica`, `max_wal_senders=5`, `max_replication_slots=5`, `hot_standby=on`; init creates extensions + replication role |
| `postgres-replica` | same image, custom entrypoint | `127.0.0.1:${POSTGRES_REPLICA_HOST_PORT:-5433}:5432`; `postgres_replica_data` | Profile `replica`; empty data dir runs `pg_basebackup -R` via 0600 `PGPASSFILE`; never migrated directly |
| `redis` | `redis:7-alpine` | `127.0.0.1:${REDIS_HOST_PORT:-6379}:6379`; `redis_data` | Runs by default; read path only when `GEO_BACKEND=redis` |
| `caddy` | `caddy:2-alpine` | `80`, `443`, `443/udp`; `caddy_data`, `caddy_config` | Profile `caddy`; proxies `/health` and `/api/*` to `web:8000`, 404 otherwise, adds security headers; `CADDY_DOMAIN=localhost` = plain HTTP, no ACME |

`web` depends on primary and Redis being healthy. Both profiles are off by default; `scripts/deploy.sh` is idempotent and `ENABLE_REPLICA=1` adds `--profile replica`. The benchmark run used a separate `kambhaau-django-perf` Compose project: web host ports removed for `--scale web=4`, Caddy on `127.0.0.1:8080`, results kept locally. Its load-test harness is not distributed in this repository; methodology and results are in [`performance.md`](performance.md).

**CI/CD (GitHub Actions):** `ci.yml` (push/PR) installs runtime+dev requirements with `uv`, runs `manage.py check` for test/local-dev/production-dummy settings, `pytest`, `bash -n` on shell scripts, and `docker compose config` validation for default/replica/caddy profiles. `deploy.yml` (push to `main` or dispatch; `production` environment) validates secrets/`APP_DIR`, SSHs with pinned `known_hosts` + key, checks out the exact `github.sha` detached, runs `scripts/deploy.sh`, optionally checks `vars.APP_URL/health`. `release.yml` (push to `main` or dispatch) runs python-semantic-release v9: Conventional Commits → version bump, `CHANGELOG.md`, commit/tag, GitHub Release; skips `chore(release):` heads. The repository is prepared for portfolio review; deploys/releases run via GitHub Actions once secrets/variables are configured. Integration tests and benchmarks are not run in CI. Full runbook, secrets, DNS/TLS, replica operations and rollback: [`deployment.md`](deployment.md).

## 4. Django module architecture

```mermaid
flowchart TD
    Client[REST client] --> Edge["optional Caddy"]
    Edge --> API
    subgraph Django["Django process (Gunicorn sync workers, config.settings.production)"]
        API["api<br/>views · serializers · permissions<br/>middleware · exceptions · urls"]
        SVC["services<br/>optimizer · search_service · search_cache<br/>matcher · privacy · ingest · job_store<br/>geo · meili · osrm_client"]
        CAT["catalog<br/>models · custom QuerySets/Managers<br/>migrations · management commands · seed"]
        CFG["config<br/>settings package · routers<br/>urls · wsgi/asgi"]
    end
    API --> SVC
    API --> CAT
    SVC --> CAT
    API --> CFG
    SVC --> CFG
    CAT -->|"ORM + parameterized raw SQL"| PG[("PostgreSQL 16 primary")]
    CAT -.->|"discovery reads via router"| REP[("PostgreSQL replica (optional)")]
    CAT -.->|"GEO_BACKEND=redis"| Redis[("Redis (optional)")]
    CAT -.->|"SEARCH_BACKEND=meilisearch"| Meili[("Meilisearch (optional)")]
    SVC -.->|"ROUTING_PROVIDER=osrm"| OSRM[("OSRM (optional)")]
```

| Path | Responsibility |
| --- | --- |
| `api/views.py`, `api/urls.py` | Thin sync DRF views for `/api/v1/*`: validate → manager/service → serialize |
| `api/serializers.py` | Request validators (ranges, enums, finite numbers, limits) + response serializers |
| `api/permissions.py`, `api/middleware.py`, `api/exceptions.py` | Fail-closed `RequireAdmin`; pre-parse `PayloadTooLargeMiddleware`; error envelope, 422 mapping, JSON 400/404/500 handlers |
| `catalog/models.py`, `catalog/managers.py` | Six ORM models + constraints; all data fetching, annotations, ordering, replica fallback, primary-only writes, PostGIS/FTS raw SQL |
| `catalog/migrations/0001_initial.py`, `0002_postgres_objects.py` | Portable schema; vendor-guarded PostgreSQL-only extensions/columns/indexes/trigger |
| `catalog/ids.py`, `catalog/seed_data.py`, `catalog/pilot_seed.json` | UUIDv7 helper; deterministic synthetic catalog (150 staples, 10 shops, 1500 prices) |
| `catalog/management/commands/` | `seed_staples` (idempotent, `--dry-run`, `--count`); `rebuild_read_indexes`; `purge_ingest_jobs` retention |
| `services/optimizer.py` | Pure landed-cost math, travel modes, freshness, ranking, best 2-stop split; routing injected |
| `services/search_service.py`, `search_cache.py` | Pure bilingual normalization/scoring; per-worker bounded FIFO cache (512 entries, TTL 15 s) |
| `services/matcher.py`, `privacy.py` | SHA-256 hashed 768-dim embeddings + cosine ≥ 0.88; regex PII redaction |
| `services/ingest.py`, `job_store.py` | Deterministic extraction/inline `process_job`; DB-backed job store; transactional `confirm_job` |
| `services/geo.py`, `meili.py`, `osrm_client.py` | Optional clients with timeouts/fallback: Redis GEO, Meilisearch (lazy 30 s probe), OSRM |
| `config/settings/*`, `routers.py`, `urls.py`, `{wsgi,asgi}.py` | Environment split; `PrimaryReplicaRouter`; root URLs/handlers; production default for WSGI/ASGI |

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
| `Shop` | `ShopQuerySet` | `active()`, `verified()` | `nearby(lat, lng, radius_km)` — PostGIS/Redis/SQLite read with `distance_km`; `register(...)` — primary insert + optional Redis write-through; `rebuild_geo_index()` |
| `CanonicalProduct` | `CanonicalProductQuerySet` | `by_ids(ids)` | `search_candidates(q, limit)` — Meili/Postgres/SQLite prefilter; `search_ranked(q, limit)` — overfetch ×3 + scoring |
| `ShopPrice` | `ShopPriceQuerySet` | `available()`, `for_shops(ids)`, `for_products(ids)`, `for_basket(product_ids, shop_ids)` | `lowest_per_product()` — `MIN(price_npr)`; `bulk_upsert_with_history(entries)` — atomic upsert + history |
| `PriceHistory` | `PriceHistoryQuerySet` | `for_shop_product(shop_id, product_id)` | Ordered newest first |
| `IngestionJob` | `IngestionJobQuerySet` | `for_user(user_id)`, `by_id(job_id)` | `by_id` returns `none()` for malformed UUIDs |

`KambhaauQuerySet` shared helpers: `execute_or_fallback()` evaluates on the routed DB and retries once on `default` only for `OperationalError`/`InterfaceError` (no self-retry on `default`); `_write_db()` resolves `router.db_for_write`, so writes never land on a standby even after `.using("replica")`.

**Pure services vs orchestration:** `optimizer`, `search_service`, `matcher` and `privacy` are pure (testable with unsaved objects); `geo`, `meili`, `osrm_client` are timeout/fallback clients; `search_cache` is in-process state. `ingest` + `job_store` are deliberate orchestration composing catalog managers (`IngestionJob`, `ShopPrice.bulk_upsert_with_history`, `User.bump_trust`) inside one transaction.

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
        datetime committed_at
    }
```

- **Fields/constraints:** `shops.location` is PG-only `GEOGRAPHY(Point,4326)` backfilled from `(lng, lat)` and synced by `trg_shops_location`; `lat`/`lng` stay portable. `aliases` is JSONB (JSON on SQLite); `unit_type` ∈ `kg|g|l|ml|pcs|pack`; `price_npr > 0`; `confidence_score` 0–1; `source_type` ∈ `merchant_manual|merchant_voice|merchant_ocr|crowd_receipt|crowd_manual`; `input_type` ∈ `voice|receipt_photo|shelf_photo|shopping_list_photo`; `status` ∈ `pending|processing|needs_review|completed|failed`. Unique `users.phone_number` and `(shop, product)`; checks cover role, lat/lng, unit value/type, price, enums, confidence. FKs: owner/submitted_by nullable `SET_NULL`; price/history shop+product `CASCADE`; `ingestion_jobs.user` NOT NULL `CASCADE`, `shop` nullable `SET_NULL`.
- **Search/vector/job fields:** `search_tsv` (PG generated STORED `tsvector`) weights `name_en`/`name_ne` A, `brand`/aliases B, `category` C. `search_embedding VECTOR(768)` is schema-ready for future embeddings; no current query reads it. `raw_extracted_json` stores only **redacted** item dicts; `committed_at` is the once-only confirm marker, `completed_at` records completion.
- **UUIDv7:** all six PKs are app-generated `catalog.ids.new_uuid()` (`uuid-utils.uuid7()`), with PG defaults `uuid_generate_v7()` from `pg_uuidv7` in migration 0002. Time-ordered IDs keep inserts local and sortable; never v4 or integer IDs (API contract enforces UUID parsing).
- **Migrations:** `0001_initial.py` is portable (SQLite + PG); `0002_postgres_objects.py` is raw SQL guarded by `vendor == "postgresql"` (no-op on SQLite): extensions (`postgis`, `pg_trgm`, `vector`, `uuid-ossp`, `pg_uuidv7`), UUIDv7 defaults, immutable `kambhaau_alias_text(jsonb)` helper (non-array JSONB → `''`), `location` backfill + trigger + GIST, generated `search_tsv` + GIN/trigram indexes, `VECTOR(768)` + HNSW, covering partial price index, and portable index re-declarations. `ops/postgres/init/001-extensions.sql` mirrors fresh-volume setup. Migrations run only on primary; the replica receives DDL via WAL replay.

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

`pg_trgm.similarity_threshold=0.25` is set at connection startup via `-c pg_trgm.similarity_threshold=0.25` in `build_databases()`.

## 6. Request flows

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

### 6.3 Voice/photo ingestion and confirmation

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as Caddy optional
    participant M as PayloadTooLargeMiddleware
    participant V as Ingest view
    participant X as ingest service
    participant J as job_store
    participant DB as PostgreSQL primary
    Note over C,DB: Phase 1 - multipart upload and inline extraction
    C->>G: POST /api/v1/ingest/voice or /image (file, optional shop_id)
    G->>M: reverse_proxy web:8000
    M->>V: Content-Length <= MAX_REQUEST_BODY_BYTES
    Note over M: oversized unsafe request -> 413 before parsing; chunked bodies fall back to DATA_UPLOAD_MAX_MEMORY_SIZE / handler400
    V->>V: validate form; shop exists; file presence; MIME allowlist; read MAX_UPLOAD_BYTES+1 into memory
    V->>J: create_job(input_type, shop_id) status pending; demo submitter lazily created
    J->>DB: INSERT ingestion_jobs
    V->>X: run_now(job_id, payload) inline (no background worker)
    X->>DB: status processing; load up to 500 products ordered name_en
    X->>X: parse JSON items; strict validation; redact PII; hashed cosine match >= 0.88
    X->>DB: save redacted items in raw_extracted_json, status needs_review (or failed + error_message)
    V-->>C: 202 {"job_id", "status": "pending"}
    Note over C,DB: Raw upload bytes are never persisted or written to disk by the app
    Note over C,DB: Phase 2 - job review and one-tap confirm
    C->>V: GET /api/v1/ingest/jobs/{job_id}
    V->>DB: IngestionJob.objects.by_id(job_id).first()
    V-->>C: 200 job (404 unknown/malformed)
    C->>V: POST /api/v1/ingest/jobs/{job_id}/confirm (X-Admin-Token, resolutions, optional shop_id)
    V->>V: RequireAdmin fail-closed gate; validate confirm fields
    V->>X: confirm_job(job_id, resolutions, shop_id)
    X->>DB: BEGIN; SELECT job FOR UPDATE; committed_at set -> return unchanged replay
    X->>DB: check needs_review, items resolved, price > 0, canonical ids exist, shop rule
    X->>DB: ShopPrice.bulk_upsert_with_history; optional User.bump_trust
    X->>DB: guarded UPDATE ingestion_jobs WHERE committed_at IS NULL -> completed
    alt guarded update matched zero rows
        X->>DB: re-fetch: committed -> rollback duplicates and return committed; else raise + rollback
    end
    X->>DB: COMMIT
    X-->>V: completed job
    V-->>C: 200 job JSON
```

- **Upload checks order:** `Content-Length > MAX_REQUEST_BODY_BYTES` (default `MAX_UPLOAD_BYTES + 65_536` = 10,065,536) → 413 from middleware before parsing; then form validation (422) → optional `shop_id` existence (422) → file presence (422) → MIME allowlist (415) → per-file `MAX_UPLOAD_BYTES` (413). `FILE_UPLOAD_MAX_MEMORY_SIZE` equals the request cap so passing bodies stay in memory. Chunked requests without `Content-Length` bypass the header gate; `DATA_UPLOAD_MAX_MEMORY_SIZE` (413 via `handler400`) and the in-view size check are the backstop (a large chunked multipart body may spool briefly to a temp file before that 413). `ALLOW_INSECURE_DEV=true` adds JSON/octet-stream MIME types locally.
- **Deterministic extractor:** accepts a JSON array or `{"items": [...]}`; `raw_name` required; optional `normalized_name`, `brand`, `unit_value`, `unit_type`; `qty` default 1 (> 0); `price_npr` required (> 0); finite numbers; client confidence ignored. Redacts `raw_name`, `normalized_name`, `brand` before storage. Matches up to 500 products using deterministic SHA-256 hashed 768-dim embeddings + cosine; ≥ 0.88 → `suggested_product_id`, `confidence=1.0`; else `suggested_product_id=null`, `confidence=round(score,3)`, `needs_review=true`. Every success ends in `needs_review`; prices are written only by confirm.
- **Confirm:** in one primary transaction: lock job row; return replay if `committed_at` set (payload ignored); require `needs_review`; apply `resolutions` with bounds checks; require all items resolved and positive prices; validate every `canonical_product_id` exists before any write (unknown → 422 field detail `canonical_product_id`); resolve shop (supplied `shop_id` must match existing job shop, or be required/existing if job has none); build entries with `source_type` by `input_type`; upsert prices+history; bump non-demo submitter trust; guarded job update with rowcount == 1. Loser path re-fetches: committed → rollback duplicate writes and return committed; else raise + rollback. POST returns 202 `{"job_id","status":"pending"}` even though extraction ran inline; GET returns persisted state.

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
- **Redis GEO (optional):** `GEO_BACKEND=redis`; derived GEO set + per-shop metadata hashes. `Shop.objects.register` writes through after primary insert (failure logged, non-fatal); `rebuild_read_indexes` reloads active shops from primary. `ShopQuerySet.nearby` issues `GEOSEARCH key FROMLONLAT lng lat BYRADIUS r km WITHCOORD WITHDIST ASC`, sorts hits `(distance_km, id)`, falls back to PostGIS on any error or empty result. Parent benchmark at 30 shops: Redis GEO was slower end-to-end (`/shops/nearby` 565 → 473 RPS, p95 206 → 254 ms) due to the extra round trip — kept opt-in for large catalogs.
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
- **Router:** `db_for_write` → `default`; `allow_migrate` → `default` only; `db_for_read` → explicit `using` hint, then loaded instance's `_state.db`, then `replica` for `CanonicalProduct`, `Shop`, `ShopPrice`, `PriceHistory`, else `default` (`User`, `IngestionJob`, contenttypes stay primary).
- **Fallback:** `execute_or_fallback()`/`_run_on_alias()` catch only `OperationalError`/`InterfaceError`, log WARNING, retry once on primary; errors already on `default` and programming errors propagate. Write helpers use `_write_db()` and ignore chained `.using("replica")`.
- **Compose standby:** `replica-entrypoint.sh` waits for primary, creates 0600 `PGPASSFILE`, and on empty `PGDATA` runs `pg_basebackup -R --checkpoint=fast` once (cleans partial data on failure); primary init creates `replicator` role and appends `host replication <user> all scram-sha-256` to `pg_hba.conf`. Primary runs `wal_level=replica`, `max_wal_senders=5`, `max_replication_slots=5`, `hot_standby=on`. Extensions/schema replicate physically; migrations run only on primary.
- **Async semantics:** neither `synchronous_commit` nor `synchronous_standby_names` is set, so writes never wait on the standby and a slow/down replica cannot stall commits. Discovery reads may briefly miss a just-written price; use `.using("default")` for read-after-write. Requiring sync standby would need `synchronous_standby_names` + `synchronous_commit`, at the cost of blocking/failing writes when no sync standby is connected. **No physical replication slot** is created: WAL is not retained for an offline standby; rebuild from fresh `pg_basebackup` if segments recycle.
- **Separate/managed standby:** only `POSTGRES_REPLICA_*` env changes; code is identical. Colocated standby is **not HA** and **not a backup**; PgBouncer/ Patroni promotion is future work. In the read-only perf run primary averaged ~0.02 cores, replica ~1.4 cores, and standby `pg_stat_activity` showed `ST_DWithin`/`to_tsquery` reads (no concurrent writes).

## 10. Concurrency, integrity and idempotency

- **Once-only confirm:** `confirm_job` runs in one `transaction.atomic` on the write DB with `select_for_update()` on the job row. A second sequential or lock-waiting confirm sees `committed_at` set and returns the job unchanged with zero writes. The final job update is guarded by `committed_at IS NULL` and must touch exactly one row; a loser on a non-locking backend re-fetches, and if committed flags rollback of its duplicate writes and returns the committed job, otherwise raises and rolls back. Parallel confirms cannot double-write history or double-bump trust.
- **Atomic price + history:** `bulk_upsert_with_history` does `update_or_create` per entry plus `bulk_create` of `PriceHistory` inside `transaction.atomic(using=write_db)` on primary. `in_stock` is set only on insert; updates refresh price/source/submitter/confidence/`verified_at`; every entry appends history with the same timestamp.
- **Confirm composition:** price/history upsert + non-demo submitter trust bump (`F("trust_score") + 1`) + guarded job update (`status="completed"`, `committed_at`/`completed_at=now`, resolved items persisted, shop recorded) commit together. Internal demo submitter (`phone 0000000000`) is stored as `submitted_by=NULL` and skipped for trust.
- **Seeding:** `seed_staples` upserts products, shops, prices in one primary transaction; re-running converges to stable UUIDv7 IDs/prices.
- **DB invariants:** unique phone, unique `(shop, product)`, positive price/unit checks, enum checks, confidence bounds, lat/lng bounds, foreign keys, PostgreSQL `location NOT NULL`. App pre-validation gives field-level 422s and validates every resolved canonical product before writes; escaping `IntegrityError` becomes generic 422 without SQL details.
- **No transaction across network routing:** basket DB reads finish before the pure optimizer (and optional OSRM calls) run; ingestion transactions contain only DB work.

## 11. Security and privacy

- **Trust boundaries:** public read endpoints (`/health`, search, nearby, basket optimize) are unauthenticated; ingestion uploads are unauthenticated with an internal demo submitter; write/confirm endpoints use the `X-Admin-Token` gate. No OTP/user auth yet.
- **Admin gate (`RequireAdmin`):** fail-closed on every request: unset `ADMIN_TOKEN` + `ALLOW_INSECURE_DEV=false` → **503**; token set → missing or wrong `X-Admin-Token` → **403** via `secrets.compare_digest` over UTF-8 bytes; unset + explicit `ALLOW_INSECURE_DEV=true` (local dev) → allowed. Applied to `POST /shops`, `POST /prices/manual`, and `POST /ingest/jobs/{id}/confirm`.
- **Production fail-fast:** `production.py` forces `DEBUG=False` and `ALLOW_INSECURE_DEV=False`; requires `DJANGO_SECRET_KEY` ≥ 32 chars and `ADMIN_TOKEN` ≥ 16 chars, rejecting placeholder markers (`change-me`, `dev-only`, `example`, `insecure`, `todo`, …); requires non-empty `DJANGO_ALLOWED_HOSTS` without `*`; enables `SECURE_SSL_REDIRECT` by default, HSTS 31536000 s with subdomains/preload, secure session/CSRF cookies, `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options: DENY`; trusts `X-Forwarded-Proto: https` from Caddy. `local.py` fails closed unless `DJANGO_SECRET_KEY` or explicit `ALLOW_INSECURE_DEV=true`.
- **CORS:** explicit `CORS_ORIGINS` (default localhost dev origins), methods `GET, POST, OPTIONS`, headers `Content-Type`, `X-Admin-Token`, credentials off. DRF has no authentication classes and defaults to `AllowAny`.
- **Upload boundary:** pre-parse `Content-Length` middleware + MIME allowlists + per-file size cap + request memory cap; accepted raw bytes stay in memory. Chunked residual is bounded by `DATA_UPLOAD_MAX_MEMORY_SIZE` and the in-view size check (documented above and in the API contract).
- **Privacy:** raw upload bytes are never persisted or written to disk by the app; only redacted item dicts go into `raw_extracted_json`. `privacy.py` redacts email-like → `[EMAIL_REDACTED]`, card-like 13–19 digits → `[NUMBER_REDACTED]`, phone (`+977` optional, 9xxxxxxxxx) → `[PHONE_REDACTED]`, 9-digit PAN → `[PAN_REDACTED]`, applied to `raw_name`, `normalized_name`, `brand`. Client confidence is ignored.
- **Job capability IDs:** `GET /api/v1/ingest/jobs/{job_id}` has no auth; anyone holding the UUID can read it (capability-style identifier). Confirm requires admin gate. Real user auth is future work.
- **Secrets/deploy:** no real secrets committed; `.env`/`.env.*` gitignored and examples contain CHANGE-ME placeholders rejected by production. Deploy uses GitHub secrets, pinned `known_hosts` + temporary key cleanup; replication password travels via 0600 `PGPASSFILE`/`\getenv`, not argv. Error envelopes hide SQL/stack traces; `DEBUG=False`.
- **SQL safety:** ORM + psycopg-parameterized raw SQL (`%s`) for search/PostGIS; `prefix_tsquery` builds tsquery only from tokenized text and still binds it.
- **Known gaps:** no rate limiting/throttling, no user auth; no automated dependency vulnerability scan or lockfile yet (requirements are range-pinned). These are roadmap items.

## 12. Performance and capacity

Measured on a shared 8-logical-CPU developer host (11.4 GiB RAM, Docker 29.7.2, Compose v5.5.0, k6 v2.4.0): 4 web containers × 3 Gunicorn sync workers, Caddy round-robin, PostgreSQL 16 primary + streaming replica, 150 seeded products / 10 shops, default Postgres search/geo backends, mixed discovery + basket workload. The harness was run locally and is not distributed in this repository; raw tables, method and CPU probes are in [`performance.md`](performance.md).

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

Current evidence: `.venv/bin/python -m pytest -q` → **174 passed, 7 skipped** (181 collected). Default `config.settings.test` uses in-memory SQLite, real rows from factories in `tests/conftest.py`, DRF `APIClient` contract tests, fake Redis GEO/Meili clients, a closed-loopback OSRM path, and an autouse cache reset. No external services or network are needed.

| Test file | Collected | Focus |
| --- | ---: | --- |
| `tests/test_ingest.py` | 29 | Upload guards, redaction, inline extraction, DB persistence/fresh-worker reads, fail-closed confirm, shop rules, trust bump, commit-once/replay/loser paths, retention |
| `tests/test_settings.py` | 25 | Settings split, DB builder/pool defaults, placeholder rejection, production fail-fast |
| `tests/test_managers.py` | 24 | QuerySet chaining/ordering/annotations, upsert + history atomicity, Redis/Meili branches with fakes, replica fallback |
| `tests/test_api.py` | 24 | Endpoint shapes, validation/error envelopes, cache, basket API, admin gate, upload 413/MIME/body-cap, CORS |
| `tests/test_optimizer.py` | 22 | Travel rates, walking cap, Haversine, staleness, ranking/partials/splits, pruning, OSRM fallback/client reuse |
| `tests/test_routers.py` | 19 | Router read/write/migrate/hint/relation rules (parameterized) |
| `tests/test_services.py` | 10 | Bilingual aliases/scoring, UUIDv7, matcher threshold, PII redaction, table names, cache TTL |
| `tests/test_meili.py` / `tests/test_geo.py` | 6 / 6 | Meili client/readiness/fallback; Redis GEOSEARCH syntax, ordering, failures |
| `tests/test_seed.py` / `tests/test_purge_ingest_jobs.py` | 5 / 4 | Deterministic seed, `--dry-run`, idempotency; retention windows |
| `tests/integration/test_postgres.py` | 6 | Opt-in real PG: schema objects/constraints/indexes/trigger, alias helper, prefix+trigram search, PostGIS nearby, basket, seed counts |
| `tests/integration/test_replica.py` | 1 | Opt-in streaming standby: `pg_stat_replication`, replica-routed reads, primary-only writes |

**Opt-in PostgreSQL integration tests** are gated by `POSTGRES_HOST` or `INTEGRATION_DB=1` plus `DJANGO_SETTINGS_MODULE=config.settings.integration`; the 7 tests in `tests/integration/` are skipped in the default run and are not run by CI. They are the only tests exercising real PostGIS/pg_trgm/pgvector SQL, generated `search_tsv`, the location trigger and streaming replication (the replica test additionally needs `POSTGRES_REPLICA_HOST` and `django_db(transaction=True)` so writes commit and reach the standby). README documents split commands (`-m "integration and not replica"` and `-m replica`) against the Compose stack; they were not executed against a live database in this pass.

**Not verified here:** live PostgreSQL integration runs; GitHub workflows executed on a remote repository (authored and locally validated; not yet exercised by a push) or an actual deploy/SSH; frontend/UI behavior; real Meili/Redis/OSRM/AI providers beyond fakes; long soak tests beyond the 20 s perf steps.

## 14. Key design decisions and trade-offs

| Decision | Alternatives | Why |
| --- | --- | --- |
| Django 5.2 + DRF monolith, sync Gunicorn | FastAPI/async services, microservices | Django house style; one deployable; sync ORM matches sync workers; simple transactions; no cross-service sagas |
| Custom QuerySets/Managers, **no repository layer** | Repository classes / ORM wrapped in service layer | Idiomatic Django chains (`Shop.objects.active().nearby(...)`); one data-access home; avoids extra abstraction over querysets |
| UUIDv7 PKs | Bigint, UUIDv4 | Time-ordered, globally unique, safe to expose; `pg_uuidv7` DB defaults + `uuid-utils` app generation, portable to SQLite tests |
| Physical async streaming replica | Sync replication, logical replication | Offloads discovery reads without making writes wait; physical WAL copies extensions/schema; async lag acceptable with fallback + `.using("default")` escape hatch |
| PostGIS `GEOGRAPHY` + GIST default | Redis GEO default, app-only Haversine | Correct indexed radius queries in the authoritative store; Redis GEO was slower at 30 shops end-to-end and remains opt-in |
| Prefix FTS first, trigram fallback only on miss; Meili opt-in | Meili default, trigram-only | GIN `search_tsv` cheap for normal autocomplete; trigram covers typos; Meili adds a stateful service for 13–17% parent-benchmark gain |
| Inline deterministic extraction + DB-backed jobs | AI queue/worker, temp files | No extra infrastructure; jobs survive across workers/restarts; raw bytes stay in memory; reproducible; AI/queue is future work |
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
├── api/                 # views, serializers, permissions, middleware, exceptions, urls
├── catalog/             # models, managers, ids, seed, migrations, management commands
├── config/              # settings/ package, routers, urls, wsgi, asgi
├── services/            # optimizer, search/cache, matcher, privacy, ingest, job_store, clients
├── tests/               # 174 unit/functional tests + tests/integration/ (7 opt-in PG tests)
├── docs/                # architecture, api-contract, deployment, performance
├── ops/                 # api entrypoint, postgres Dockerfile/init/replica entrypoint
├── scripts/             # deploy.sh, server-bootstrap.sh
├── Dockerfile           # Python 3.12 slim, non-root app, Gunicorn
├── docker-compose.yml   # primary, redis, web, profile replica, profile caddy
├── Caddyfile            # optional HTTPS ingress config
├── requirements.txt / requirements-dev.txt  # runtime / runtime + tests + release tooling
├── pyproject.toml       # pytest + python-semantic-release config
├── .env.example / .env.production.example   # placeholders only; real .env ignored
└── .github/workflows/   # ci.yml, deploy.yml, release.yml
```

**Roadmap:** real phone/OTP auth and per-user authorization; live Gemini/Whisper adapters behind the extractor interface plus Celery/ARQ workers and possibly Redis-backed job/rate-limit state; PgBouncer/Patroni-style failover/promotion and multiple lag-aware read replicas; performance work (move loadgen off host, tune replica SQL/indexes, precomputed nearby-price materialization, numeric lat/lng bounding-box prefilter, split-pair capping, vector search using the existing `VECTOR(768)` + HNSW schema); operational hardening (dependency scanning/lockfile, throttling, richer metrics/tracing, more live integration/perf coverage); API versioning/deprecation policy and an OpenAPI export if clients need it. Frontend/PWA stays out of scope.

## 16. Glossary

- **Landed cost** — item subtotal + round-trip travel in NPR, rounded to paisa (2dp); exposed as `total_landed_cost_npr`.
- **Canonical product** — master catalog item (`canonical_products`) with bilingual names, aliases, unit size/type; prices point to it.
- **Stale price** — `verified_at` missing or older than `STALENESS_DAYS` (default 14); exposed as `is_stale` on basket lines.
- **Partial option** — shop stocking only some requested items; capped at five, never mixed into `results`.
- **Best split** — cheapest two-shop tour covering every item, each item to cheaper stop, with `savings_npr` vs cheapest complete single shop (or 0.0).
- **`needs_review`** — ingestion job state after successful<｜begin▁of▁sentence｜>ll extraction; items may be pre-suggested but prices are uncommitted.
- **`committed_at`** — timestamp set once when confirmation commits prices, history and trust; its presence makes replay return the job unchanged.
- **UUIDv7** — time-ordered UUID v7 used for every primary key.
- **Replica** — PostgreSQL physical streaming standby (`pg_basebackup -R`) that serves discovery reads when configured; writes/migrations stay primary.
- **Prefix-first search** — `search_tsv` GIN lookup via `to_tsquery('simple', token:*)`; pg_trgm `%` fallback only on zero rows.
- **Admin gate (`RequireAdmin`)** — fail-closed `X-Admin-Token` check on write and confirm endpoints: 503 unset outside explicit dev mode, 403 mismatch.
