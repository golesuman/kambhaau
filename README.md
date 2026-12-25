# KamBhaau — Django + DRF grocery price-discovery backend

> **सस्तो सामान, छोटो बाटो — सबैभन्दा कम कुल खर्च।**
> _Find the lowest total grocery cost near you — item prices + travel factored in._

KamBhaau is a backend-only, portfolio-grade Django 5.2 + Django REST Framework service for hyper-local grocery price discovery in Nepal. A shopper builds a bilingual (Nepali/English) basket and the API ranks nearby shops by **total landed cost** — item prices plus round-trip travel — and can find a cheaper two-stop split. It ships with deterministic ingestion, transactional-outbox-backed Celery background workers, an optional async read replica, idempotency keys for important writes, real database constraints, a measured benchmark documented in [`docs/performance.md`](docs/performance.md), and a deterministic test suite that needs no external services.

```
total_landed_cost_npr = round(item_subtotal + travel_cost, 2)
item_subtotal         = round(Σ(unit_price_npr × qty), 2)
travel_cost           = round(round_trip_km × rate_per_km, 2)   # public transport: Rs 20 flat round trip
```

**Highlights**

- **Django 5.2 + DRF** monolith, sync Gunicorn workers, thin views; no microservices or frontend scope.
- **Custom QuerySet/Manager data layer** (`objects = XQuerySet.as_manager()`) — idiomatic Django chains, **no repository layer**.
- **PostgreSQL 16 + PostGIS + pg_trgm + pgvector + pg_uuidv7**: real spatial queries, generated full-text search, trigram fallback, UUIDv7 primary keys.
- **Optimized bilingual autocomplete**: prefix-first FTS, overfetch ×3 + Python rescoring, 15 s bounded per-worker cache, deferred nearby-price lookup.
- **Landed-cost optimizer**: complete single-shop ranking, top-5 partial options, best two-stop split with savings math; Haversine default, optional OSRM.
- **Privacy-first ingestion**: deterministic extractor, PII redaction, raw upload bytes never persisted, pre-parse request body cap, async worker pipeline; once-only transactional confirm.
- **Transactional outbox + Celery workers**: uploads/registrations write a domain change and outbox event in one transaction; a relay publishes to Redis-backed Celery queues (RabbitMQ swappable via `CELERY_BROKER_URL`), workers process ingestion and optional Redis GEO sync, beat runs daily purges; retries with exponential backoff and a dead-letter state. Local/test default to eager inline delivery with no Redis or worker.
- **`Idempotency-Key` replay layer**: Stripe-style optional header on `POST /prices/manual`, `POST /shops` and `POST /ingest/jobs/{id}/confirm`; same key + same body replays the stored 2xx response with `Idempotency-Replayed: true` and no duplicate side effects; same key + different body or a fresh in-progress lease returns 409.
- **Uniform API envelope**: every `/api/v1/*` response (success and every error family) is `{"success": bool, "data": ..., "error": ...|null, "meta": {}}`; `/health` stays plain `{"status": "ok"}`. A small `api/responses.py` helper wraps success payloads, and the exception/middleware/handler paths emit the same shape.
- **Optional streaming read replica** with production-only router and automatic primary fallback for connection errors.
- **Measured performance** (4 web containers + replica, k6): **496.1 req/s** max sustainable step, **p95 211.3 ms / p99 312.9 ms**, **0 errors**; CPU-bound with `postgres-replica` the hottest container. (Measured before worker/beat/relay were added to Compose; indicative only.)
- **253 passing tests** (7 opt-in PostgreSQL integration tests skipped by default; 260 collected), CI/deploy/release workflows included and locally validated.

**Tech stack**

| Layer | Tools |
| --- | --- |
| Runtime | Python 3.12, Django 5.2, Django REST Framework, Gunicorn 23 (sync workers), Celery 5 (workers/beat), Redis broker by default (RabbitMQ URL swappable) |
| Data | PostgreSQL 16, PostGIS, pg_trgm, pgvector, pg_uuidv7, psycopg 3 (`[binary,pool]`) |
| Background | `outbox` + `idempotency` apps, `services/tasks.py`, Celery worker queues `ingest` / `indexing` / `maintenance`, relay command, beat scheduler |
| Optional services | Redis 7 (Celery broker DB 1; optional GEO read index on DB 0), Meilisearch (search index), OSRM (routing) |
| Ops / CI | Docker, Docker Compose, Caddy 2 (optional TLS), GitHub Actions, python-semantic-release |
| Tests / perf | pytest, pytest-django, uv; k6 used for the benchmark |

## Architecture at a glance

```mermaid
flowchart LR
    Client["REST client / curl"] --> Caddy["Caddy 2 (optional profile)<br/>HTTPS + reverse proxy"]
    Client -.->|direct :8000 in Compose demo| Web
    Caddy --> Web["Django + DRF on Gunicorn :8000<br/>api · services · catalog · outbox · idempotency · config"]
    Web -->|"domain write + outbox row (one txn)"| PG[("PostgreSQL 16 primary<br/>PostGIS · pg_trgm · pgvector · pg_uuidv7")]
    PG -.->|async WAL streaming| Rep[("PostgreSQL streaming replica<br/>optional profile: replica")]
    Web -.->|discovery reads via router| Rep
    Relay["relay: publish_outbox --loop"] -->|claim due rows| PG
    Relay -->|"dispatch (outside txn)"| Broker[("Redis 7 DB 1<br/>Celery broker (default)")]
    Broker --> Worker["Celery worker<br/>ingest · indexing · maintenance"]
    Worker -->|"job status/items, optional GEO sync"| PG
    Beat["Celery beat<br/>daily/hourly maintenance"] --> Broker
    Worker -.->|GEO_BACKEND=redis, DB 0| Redis[("Redis 7<br/>optional GEO read index")]
    Web -.->|GEO_BACKEND=redis| Redis
    Web -.->|SEARCH_BACKEND=meilisearch| Meili[("Meilisearch<br/>optional search")]
    Web -.->|ROUTING_PROVIDER=osrm| OSRM[("OSRM<br/>optional routing")]
```

- **`api/`** — thin DRF views, serializers, admin permission, body-cap middleware, error envelope; protected writes use the `Idempotency-Key` mixin.
- **`services/`** — pure optimizer/search scoring/matcher/privacy/cache plus timeout/fallback clients, ingestion orchestration, maintenance use cases and Celery tasks (`services/tasks.py`).
- **`catalog/`** — seven models (the six domain tables + `ingestion_jobs`), custom QuerySets/Managers (all data access), migrations, seed data, management commands.
- **`outbox/`** — transactional outbox model/manager, relay, `publish_outbox` management command (compose `relay` service).
- **`idempotency/`** — `IdempotencyRecord` model/manager, DRF `IdempotentWriteMixin` (header validation, fingerprint, claim/complete/replay).
- **`config/`** — settings package (`base/local/test/production/integration`), Celery app (`config/celery.py`), primary/replica router, URLs, WSGI/ASGI.

Full diagrams, data model, request flows, replica semantics and design trade-offs: [`docs/architecture.md`](docs/architecture.md).

## What it does

**Bilingual search (`GET /api/v1/search`)**

- Normalizes NFKD + casefold and scores exact/substring/ratio similarity over English name, Nepali name, brand and aliases; floor `0.25`, sorted `(-score, name_en)`, overfetch `limit × 3`. `chaamal`, `chamal`, `चामल` and `jeera masino` all find Jeera Masino Rice.
- Postgres path tries prefix `to_tsquery('simple', token:*)` on generated `search_tsv` (GIN) first; pg_trgm `%` on names/aliases runs only when prefix finds nothing. Optional Meilisearch falls back to Postgres on any problem.
- Coordinates are optional (`lat`/`lng` together, radius ≤ 10 km, default 3 km, limit 1–20); `min_nearby_price_npr` is null without coordinates and otherwise comes from in-stock prices in nearby shops for the final page only.
- Search cache is per-worker, bounded (512 entries), TTL 15 s (`SEARCH_CACHE_TTL_SECONDS=0` disables).

**Landed-cost basket optimizer (`POST /api/v1/basket/optimize`)**

| `travel_mode` | Cost | Candidate radius |
| --- | --- | --- |
| `walking` | Rs 0/km | capped at **1.5 km** |
| `motorbike` | Rs 4.5/km | requested radius |
| `public_transport` | **Rs 20 flat** round trip | requested radius |
| `car` | Rs 18/km | requested radius |

- `results`: shops stocking every item, sorted by total landed cost (ties by shop id). `partial_options`: top 5 shops missing items, never mixed into `results`. `best_split` (when `allow_split_stops=true`): every eligible shop pair considered, each item assigned to the cheaper stop, routing pruned once a candidate's subtotal cannot beat the best split; `savings_npr` is vs the cheapest complete single shop (0.0 when none exists).
- Default route is Haversine × 2 × 1.35 with zero external calls; `ROUTING_PROVIDER=osrm` adds timeout + per-call Haversine fallback.
- `is_stale` marks prices older than `STALENESS_DAYS` (default 14).

**Privacy-first ingestion (`POST /api/v1/ingest/voice|image`, `GET .../jobs/{id}`, `POST .../confirm`)**

- Multipart upload checks: body cap from `Content-Length` rejected **before** parsing by middleware (413), then form/shop checks (422), file presence (422), MIME allowlist (415), per-file `MAX_UPLOAD_BYTES` (413). Accepted bodies stay in memory; raw bytes are never persisted or written to disk by the app. The request decodes the deterministic JSON/transcript extractor and pre-redacts candidate strings, stages them on the pending job (`pending_input_json`, never exposed by the API; only known flat scalar keys survive — nested/unknown values are dropped and non-finite JSON numbers (`NaN`/`Infinity`) become a JSON-safe `"NaN"` sentinel), creates `ingestion.requested` in `outbox_events`, commits, and returns `202` with envelope data `{"job_id", "status": "pending"}`. There is no inline matching in the request.
- A relay claims committed outbox rows and dispatches `services.tasks.process_ingestion` to the `ingest` queue. The worker validates the staged candidates, redacts again, matches up to 500 products via SHA-256 hashed 768-dim embeddings with cosine ≥ 0.88, and writes `needs_review` (or `failed` + `error_message`) plus redacted `raw_extracted_json`; staged input is cleared. Invalid input (including a non-finite number sentinel or dropped required field) fails immediately; transient exceptions retry up to 3 times with backoff, then mark the job failed. Duplicate/terminal deliveries are no-ops. Local/test defaults (`CELERY_TASK_ALWAYS_EAGER=true`) run the relay inline right after the transaction, so no Redis or worker is needed; the eager pass catches secondary relay failures (warning logged, row left pending) so a committed request never turns into a 500. Inside an `Idempotency-Key` request, handler-queued eager dispatch (shop GEO sync) is deferred until the outer idempotency transaction commits and is dropped on rollback, so rolled-back writes never touch Redis.
- GET returns `status: "pending"` with `items: []` until the worker finishes; polling then reaches `needs_review` or `failed`. Outbox events are internal (not part of the public API).
- Confirm is admin-gated and transactional: row lock + `committed_at` replay check + pre-write validation (`canonical_product_id`, shop rules) + atomic price upsert/history/trust bump + guarded update; concurrent confirms cannot double-commit. The same endpoint also accepts an optional `Idempotency-Key` header for response replay (see below). Write endpoints use fail-closed `X-Admin-Token` (503 when unset outside explicit dev opt-in, 403 on mismatch).

**Idempotency-Key for important writes**

- Optional `Idempotency-Key` header (1–255 chars, `[A-Za-z0-9._:-]`) on `POST /api/v1/prices/manual`, `POST /api/v1/shops` and `POST /api/v1/ingest/jobs/{job_id}/confirm`. Without the header, behaviour is unchanged. The header is honoured only on `POST`; other methods take the normal DRF route (e.g. `PUT` with a bad body and a key returns 405, not 422).
- Scopes (`prices.manual`, `shops.create`, `ingest.confirm`) are operation names, so the same key can be reused independently on different operations. The request fingerprint is SHA-256 over method, scope, path and canonical validated body; same key + different fingerprint → `409 idempotency_conflict` with no writes.
- The idempotency row, business writes and stored 2xx response commit in one transaction; `complete()` must update exactly one in-progress row or the transaction rolls back. Replaying the same key + body returns the stored status/body with `Idempotency-Replayed: true` (exposed cross-origin via `CORS_EXPOSE_HEADERS`) and executes nothing again (no extra price history, trust bump, shop/outbox event or GEO sync). A fresh `in_progress` lease for the same key → `409 idempotency_in_progress`; after `IDEMPOTENCY_LOCK_TIMEOUT_SECONDS` (60) the same request may take over the stale lease. Invalid keys → `422 validation_failed` with field `Idempotency-Key`; admin gate (403/503) and validation errors never create rows.
- Records carry `expires_at` (`IDEMPOTENCY_TTL_HOURS`, 24); expired rows are treated as absent on claim and removed by the hourly `purge_idempotency_task` beat task.
- Example:

```sh
curl -X POST http://127.0.0.1:8000/api/v1/prices/manual \
  -H 'Content-Type: application/json' -H 'X-Admin-Token: <token>' \
  -H 'Idempotency-Key: price-batch-2026-12-25-a' \
  -d '[{"shop_id":"<uuid>","product_id":"<uuid>","price_npr":125.5,"source_type":"merchant_manual"}]'
# retry the exact same request (e.g. after a timeout): same JSON + header → stored response,
# header Idempotency-Replayed: true; changing the body with the same key → 409 idempotency_conflict
```

The mechanism is generic (operation scope + fingerprint + stored response) and is the same primitive a future order/stock/payment-gateway endpoint would use; KamBhaau has no payments, orders or stock models today.

**Scope guardrail:** price discovery only — no checkout, payments, POS, tax invoices, IRD/CBMS e-billing, fiscal numbering, delivery, or frontend/PWA.

## Measured performance

From [`docs/performance.md`](docs/performance.md) (single shared 8-logical-CPU host, Docker Compose, k6 v2.4.0, 150 seeded products / 10 shops):

| Metric | Result |
| --- | --- |
| Topology | 4 `web` containers × 3 Gunicorn sync workers (12 workers), Caddy round-robin, Postgres 16 primary + streaming replica |
| Max sustainable step (target 500 req/s, 20 s) | **496.1 req/s achieved, 0% failed, p50 20.3 ms, p95 211.3 ms, p99 312.9 ms** |
| First saturated step (target 750 req/s) | **480.3 req/s achieved, 0% failed, 4,272 dropped, p95 3,167.3 ms, p99 3,337.8 ms** |
| Bottleneck | **CPU-bound at host level, not memory**: host 91.7% busy at 500 / 94.9% at 750; project containers use ~5.3–5.4 cores (web ~3.35–3.40 total, **`postgres-replica` ~1.39–1.41 hottest**, Caddy ~0.5–0.6), k6 + unrelated host work ~2.0–2.3 cores; RAM 7.7–8.0 GiB of 11.4 GiB, swap flat |
| Replica evidence | `pg_stat_replication.state=streaming`; standby `pg_is_in_recovery=t`; post-load standby `pg_stat_activity` showed `ST_DWithin` and `to_tsquery` connections |
| Load balancing | web-1..4 served 15,234 / 15,511 / 15,437 / 15,275 request log lines (~24.8–25.2% each) |

The run used 150 seeded products and 10 shops with default Postgres search/geo backends; it is an indicative benchmark on a shared developer machine, not a production sizing guarantee. The benchmark harness (k6 workload, Compose override, CPU/memory sampler) was run locally for these measurements and is intentionally not distributed in this repository; methodology, raw tables, CPU/memory probes and caveats are in [`docs/performance.md`](docs/performance.md).

## Quickstart (uv, no Docker needed)

```sh
cd kambhaau-django
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt

# 1. Tests (in-memory SQLite; no external services or network)
.venv/bin/python -m pytest -q

# 2. Local dev server on SQLite (manage.py defaults to config.settings.local)
#    Local settings fail closed: pick ONE explicit opt-in before running:
export ALLOW_INSECURE_DEV=true          # dev-only shortcuts
# or: export DJANGO_SECRET_KEY="$(openssl rand -hex 32)"
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py migrate
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py seed_staples
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py runserver 127.0.0.1:8000
curl http://127.0.0.1:8000/health
curl 'http://127.0.0.1:8000/api/v1/search?q=chaamal&limit=5'
```

Local settings default to `DEBUG=True` but not to insecure mode: without `DJANGO_SECRET_KEY` or an explicit `ALLOW_INSECURE_DEV=true`, `manage.py` exits with an instructive `RuntimeError`. `ALLOW_INSECURE_DEV=true` enables the dev `SECRET_KEY` fallback, JSON fake uploads, and tokenless admin writes when `ADMIN_TOKEN` is unset; `local.py` is never used by WSGI/ASGI or the container. `local.py` also defaults `CELERY_TASK_ALWAYS_EAGER=true`: the post-transaction eager relay dispatches tasks inline, so runserver needs no Redis broker or worker (export `CELERY_TASK_ALWAYS_EAGER=false` to enqueue to a broker instead). Against a local PostgreSQL with the ops image/extensions, omit `DJANGO_DB_ENGINE` (defaults: `POSTGRES_HOST=localhost`, user/db/password `kambhaau`, port 5432).

## Quickstart (Docker Compose, local demo)

```sh
cp .env.example .env
chmod 600 .env
# .env.example ships CHANGE-ME placeholders; production settings reject them.
sed -i \
  -e "s|^DJANGO_SECRET_KEY=.*|DJANGO_SECRET_KEY=$(openssl rand -hex 32)|" \
  -e "s|^ADMIN_TOKEN=.*|ADMIN_TOKEN=$(openssl rand -hex 24)|" \
  -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(openssl rand -hex 24)|" \
  -e "s|^POSTGRES_REPLICATION_PASSWORD=.*|POSTGRES_REPLICATION_PASSWORD=$(openssl rand -hex 24)|" \
  .env
docker compose up -d --build
curl http://127.0.0.1:8000/health                # {"status": "ok"}
docker compose exec web python manage.py seed_staples
# Validate only (no containers started):
docker compose --env-file .env.example config --quiet
docker compose --env-file .env.example --profile replica config --quiet
docker compose --env-file .env.example --profile caddy config --quiet
```

Services: `postgres-primary` (PostgreSQL 16 + PostGIS + pg_trgm + pgvector + pg_uuidv7), `redis` (Celery broker DB 1; optional GEO index DB 0), `web` (Gunicorn, non-root, production settings), `worker` (Celery worker on queues `ingest,indexing,maintenance`), `beat` (Celery beat scheduler) and `relay` (`manage.py publish_outbox --loop`). The last three reuse the `web` image but override the entrypoint so they never migrate or rebuild indexes; they wait for `web` to be healthy (migrations applied) and Redis to be healthy. Optional profiles: `--profile replica` adds a streaming standby; `--profile caddy` adds the HTTPS reverse proxy. The `web` entrypoint runs migrations and warms optional derived read indexes once before Gunicorn starts.

## Settings split

Pick a settings module with `DJANGO_SETTINGS_MODULE` (`manage.py` defaults to `local`; WSGI/ASGI and the container default to `production`; pytest uses `test`; integration tests use `integration`).

| Module | Used by | Behaviour |
| --- | --- | --- |
| `base.py` | imported by all | Apps, middleware, `build_databases()`, DRF JSON-only + error handler, CORS, runtime knobs, logging, body/memory caps. Never sets a usable `SECRET_KEY`; locked domain constants live in `services/optimizer.py` / `services/matcher.py`. |
| `local.py` | `manage.py` default | `DEBUG=True` by default; localhost hosts; console logging; `ALLOW_INSECURE_DEV=False` by default (fail closed); `CELERY_TASK_ALWAYS_EAGER=True` and `CELERY_TASK_EAGER_PROPAGATES=True` by default (no broker/worker needed; inline task failures surface and the outbox row is retried instead of being marked published); strips any replica alias and never installs the router. |
| `test.py` | pytest | `DEBUG=False`, fixed test key, SQLite `:memory:`, `ALLOW_INSECURE_DEV=True`, pinned knobs, search cache TTL `0`, Celery eager + propagate `True` with `memory://` broker (no Redis/worker), single database. |
| `integration.py` | Opt-in PostgreSQL tests | Real PostgreSQL primary from `POSTGRES_*`; same replica/router wiring as production when `POSTGRES_REPLICA_HOST` is set; psycopg pool disabled for pytest-django; Celery eager with `memory://` broker (no worker needed). |
| `production.py` | WSGI/ASGI, container | `DEBUG=False`, `ALLOW_INSECURE_DEV=False` forced; `CELERY_TASK_ALWAYS_EAGER=False` forced (env ignored); requires `DJANGO_SECRET_KEY` (≥32 chars) and `ADMIN_TOKEN` (≥16 chars) rejecting placeholder markers; requires non-empty `DJANGO_ALLOWED_HOSTS` without `*`; secure TLS/HSTS/cookie defaults from env; installs `PrimaryReplicaRouter` only when a replica alias exists; real Celery worker/beat/relay via compose. |

## API endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health`, `/api/v1/health` | Liveness: `{"status":"ok"}` |
| `GET` | `/api/v1/search` | Bilingual search (`q` 1–120, optional `lat`+`lng` together, `radius_km`, `limit` 1–20) |
| `GET` | `/api/v1/shops/nearby` | Active shops within radius, nearest first (`lat`, `lng`, `radius_km` ≤ 10) |
| `POST` | `/api/v1/shops` | Register a shop (admin gate); `201`; optional `Idempotency-Key` (`shops.create`) |
| `POST` | `/api/v1/basket/optimize` | Complete ranking, partial options, best two-stop split |
| `POST` | `/api/v1/prices/manual` | Upsert prices + append history (admin gate); optional `Idempotency-Key` (`prices.manual`) |
| `POST` | `/api/v1/ingest/voice` | Multipart voice note → pending job + outbox event (`202`); worker completes |
| `POST` | `/api/v1/ingest/image` | Multipart receipt/shelf/list photo + `input_type` → pending job + outbox event (`202`); worker completes |
| `GET` | `/api/v1/ingest/jobs/{job_id}` | Job status and items (`404` unknown/malformed); `pending` has `items: []` |
| `POST` | `/api/v1/ingest/jobs/{job_id}/confirm` | One-tap confirm (admin gate), internal `committed_at` replay, optional `shop_id` when job has none; optional `Idempotency-Key` (`ingest.confirm`) |

**Response envelope (all `/api/v1/*` responses).** Success bodies are
`{"success": true, "data": <endpoint payload>, "error": null, "meta": {}}`; errors are
`{"success": false, "data": null, "error": {"code", "message", "details"}, "meta": {}}`.
Endpoint payloads (search `{query, results}`, nearby `{shops}`, shop object, prices
`{updated, price_ids}`, basket `{results, partial_options, best_split, routing, count}`,
ingest `{job_id, status}`, job `{job_id, status, input_type, items, error_message}`)
are unchanged inside `data`. HTTP status codes are unchanged; `meta` is always `{}`
today. This is a breaking shape change from the earlier flat bodies (0.x).
`GET /health` and `/api/v1/health` are the explicit exception and stay plain
`{"status": "ok"}` for probes.

Error codes: `unauthorized` 401, `forbidden` 403, `not_found` 404, `method_not_allowed` 405, `conflict` 409 (generic), `idempotency_conflict` / `idempotency_in_progress` 409 (Idempotency-Key), `payload_too_large` 413, `unsupported_media_type` 415, `validation_failed` 422 (DRF validation/parse errors are mapped from 400 to 422), `service_unavailable` 503 (other statuses → `http_error`). CORS allows `Content-Type`, `X-Admin-Token` and `Idempotency-Key`, and exposes `Idempotency-Replayed`. Full shapes and rules: [`docs/api-contract.md`](docs/api-contract.md).

**Background knobs** (see `.env.example`): `CELERY_BROKER_URL` (default `redis://localhost:6379/1`; compose `redis://redis:6379/1`; RabbitMQ e.g. `amqp://user:pass@rabbitmq:5672//` works unchanged), `CELERY_RESULT_BACKEND` (empty = ignored results), `CELERY_TASK_ALWAYS_EAGER` (false in Compose and forced false in production; true by default in local/test), `CELERY_WORKER_CONCURRENCY` (2), `OUTBOX_MAX_ATTEMPTS` (5), `OUTBOX_CLAIM_TIMEOUT_SECONDS` (60), `OUTBOX_POLL_INTERVAL_SECONDS` (1), `OUTBOX_BATCH_SIZE` (100), `OUTBOX_MAX_BACKOFF_SECONDS` (3600), `OUTBOX_RETENTION_DAYS` (7), `OUTBOX_FAILED_RETENTION_DAYS` (30), `INGEST_STUCK_MINUTES` (15), `IDEMPOTENCY_TTL_HOURS` (24), `IDEMPOTENCY_LOCK_TIMEOUT_SECONDS` (60).

## Replica (optional read scaling)

Write traffic always goes to the primary. With `POSTGRES_REPLICA_HOST` set in production, `PrimaryReplicaRouter` sends discovery reads (`CanonicalProduct`, `Shop`, `ShopPrice`, `PriceHistory`) to `replica`; custom QuerySets retry once on the primary on `OperationalError`/`InterfaceError`. Replication is asynchronous, so discovery reads may briefly miss a just-written price; callers needing read-after-write can use `.using("default")`.

```sh
# Demo: same server via Compose profile (fresh primary initialises the replication role)
docker compose --profile replica up -d
# enable app reads from the standby in .env:
#   ENABLE_REPLICA=1
#   POSTGRES_REPLICA_HOST=postgres-replica
docker compose --profile replica up -d --build
docker compose exec postgres-primary \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT client_addr, state, sync_state FROM pg_stat_replication;"'
```

For a separate or managed PostgreSQL standby, point the same env vars at it — no code changes: `POSTGRES_HOST=primary.db.example`, `POSTGRES_REPLICA_HOST=replica.db.example` (plus optional `POSTGRES_REPLICA_PORT/DB/USER/PASSWORD`). The colocated standby **is** a real physical `pg_basebackup -R` standby, but it is **not high availability** (one VPS failure takes both databases down) and **not a backup** (bad migrations replicate too). PgBouncer pooling and Patroni-style failover are out of scope.

## Project structure

```text
kambhaau-django/
├── api/            views, serializers, permissions, middleware, exceptions, urls
├── catalog/        models, custom managers, ids, seed data, migrations, commands
├── outbox/         OutboxEvent model/manager, relay, publish_outbox command, migration
├── idempotency/    IdempotencyRecord model/manager, IdempotentWriteMixin, migration
├── config/         settings/{base,local,test,production,integration}, celery, routers, urls, wsgi/asgi
├── services/       optimizer, search_service, search_cache, matcher, privacy, ingest, job_store, geo, meili, osrm_client, maintenance, tasks
├── tests/          253 unit/functional tests + tests/integration/ (7 opt-in PG tests)
├── docs/           architecture, api-contract, deployment, performance
├── ops/            api entrypoint, postgres Dockerfile/init/replica entrypoint
├── scripts/        deploy.sh, server-bootstrap.sh
├── Dockerfile / docker-compose.yml / Caddyfile
├── requirements.txt / requirements-dev.txt / pyproject.toml
└── .github/workflows/  ci.yml, deploy.yml, release.yml
```

## Testing

```sh
.venv/bin/python -m pytest -q                 # 253 passed, 7 skipped (260 collected)
.venv/bin/python -m pytest tests/test_api.py -q
DJANGO_SETTINGS_MODULE=config.settings.test .venv/bin/python manage.py check
ALLOW_INSECURE_DEV=true DJANGO_SETTINGS_MODULE=config.settings.local .venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=config.settings.production \
  DJANGO_SECRET_KEY=ci-only-secret-key-0123456789abcdef0123456789abcdef \
  ADMIN_TOKEN=ci-only-admin-token-0123456789abcdef \
  DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 SECURE_SSL_REDIRECT=false \
  .venv/bin/python manage.py check
```

The default suite uses pytest-django with in-memory SQLite, real rows from factories in `tests/conftest.py`, fake Redis GEO/Meili clients, a closed OSRM path and an autouse cache reset — no external services or network. Celery runs eagerly with a `memory://` broker, and outbox relay tests patch task dispatch and pass explicit timestamps, so no Redis/RabbitMQ/Celery worker is started.

New/updated coverage in this pass: `tests/test_outbox.py` (16: concurrency-safe dedupe insert inside an outer transaction, claim leases/timeouts, backoff/dead-letter, relay retries, `publish_outbox` single-pass/loop/signals, terminal-timestamp outbox purge) · `tests/test_tasks.py` (25: async ingest staging/relay/worker/retries/idempotency, eager relay failure isolation, flat-schema staging sanitization, non-finite JSON staging/worker failure, geo sync, retention task, Celery routes/beat config) · `tests/test_idempotency.py` (28: replay/conflict/in-progress/stale takeover/rollback/validation/auth/purge, non-POST 405, incomplete-transition rollback, deferred GEO dispatch only after commit, manager semantics) · `tests/test_settings.py` (31: Celery/outbox/idempotency env defaults, RabbitMQ swap, pinned test settings, production forces eager off) · `tests/test_purge_ingest_jobs.py` (5: stuck processing/stuck-minutes) · `tests/test_api.py` (27: all endpoint success/error bodies asserted through envelope helpers, envelope key order, CORS preflight + exposed replay header, contract tests; note `tests/test_ingest.py` (29) and `tests/test_tasks.py`/`tests/test_idempotency.py` were updated for the envelope) · `tests/integration/test_postgres.py` (6: opt-in PostgreSQL schema/read assertions now unwrap the response envelope). `tests/conftest.py` adds `envelope`, `success_data` and `error_data` helpers asserting `success/data/error/meta` on every checked response.

### PostgreSQL integration tests (opt-in, not run by default)

`tests/integration/` holds 7 tests marked `integration` (6 in `test_postgres.py` + 1 `replica` test in `test_replica.py`) covering real PostgreSQL schema objects/trigger/indexes, prefix+trigram search, PostGIS nearby, basket optimize, seed counts, and streaming-replica routing. They are skipped unless `POSTGRES_HOST` (or `INTEGRATION_DB=1`) **and** `DJANGO_SETTINGS_MODULE=config.settings.integration` are set; CI does not run them. These tests were not executed against a live PostgreSQL instance during this documentation pass. Run them against the Compose stack as two separate suites:

```sh
# 1. Owner-run Compose primary (pytest never starts Docker itself)
docker compose up -d postgres-primary redis

# 2. Primary-only integration tests (credentials match Compose defaults)
POSTGRES_HOST=localhost POSTGRES_PASSWORD=<from .env> \
DJANGO_SETTINGS_MODULE=config.settings.integration \
  .venv/bin/python -m pytest -m "integration and not replica" -q

# 3. Optional replica test in a separate run (standby published on host port 5433)
docker compose --profile replica up -d postgres-replica
POSTGRES_HOST=localhost POSTGRES_PASSWORD=<from .env> \
POSTGRES_REPLICA_HOST=localhost POSTGRES_REPLICA_PORT=5433 \
DJANGO_SETTINGS_MODULE=config.settings.integration \
  .venv/bin/python -m pytest -m replica -q
```

## Ops and releases

- **CI** (`.github/workflows/ci.yml`): installs dev requirements via `uv`, runs `manage.py check` for test/local-dev/production (dummy env), `pytest`, `bash -n` on deploy scripts, and `docker compose config` for default, replica and caddy profiles.
- **Deploy** (`.github/workflows/deploy.yml`): SSHes with a pinned `known_hosts`/key to fetch and check out the exact `github.sha` detached, then runs idempotent `scripts/deploy.sh`; optional `APP_URL` health check.
- **Release** (`.github/workflows/release.yml`): python-semantic-release v9 turns Conventional Commits into semver/CHANGELOG/tag/GitHub Release on `main` (`fix`/`perf` patch, `feat` minor, breaking major at ≥1.0, otherwise no release for docs/chore/ci/test/refactor/build/style).
- **Idempotency key hygiene:** expired `IdempotencyRecord` rows are removed by `purge_idempotency_task` hourly; records are keyed by `(scope, key)` and store request hash + replayable 2xx response only (no credentials). Do not put secrets in `Idempotency-Key` values; they are stored with the record.
- **Scheduled maintenance (Celery beat):** `worker` consumes queues `ingest,indexing,maintenance`; `beat` runs `purge_ingest_jobs_task` daily 03:00 UTC, `purge_outbox_task` daily 03:15 UTC (rows older than `OUTBOX_RETENTION_DAYS=7` by `published_at`, dead-lettered rows older than `OUTBOX_FAILED_RETENTION_DAYS=30` by `failed_at`; pending/in-progress rows are never purged) and `purge_idempotency_task` hourly at :30 (expired `Idempotency-Key` rows). `purge_ingest_jobs` marks stale `pending` jobs and `processing` jobs older than `INGEST_STUCK_MINUTES` (default 15 min; `--stuck-minutes`) failed, deletes failed/completed jobs older than `--older-than-days` (14) and `needs_review` jobs older than `--needs-review-days` (30); committed prices/history survive. The management command remains runnable manually (`docker compose exec web python manage.py purge_ingest_jobs`).
- **Full runbook** (repo setup, SSH key, server bootstrap, `.env`, DNS/TLS, secrets/vars, replica operations, rollback, troubleshooting): [`docs/deployment.md`](docs/deployment.md). **Status:** deployment files were authored and locally validated (YAML parse, `bash -n`, `docker compose config`, `manage.py check`); the repository is prepared for portfolio review, and deploys/releases run via GitHub Actions when their secrets/variables are configured.

## Docs index

| Document | What is inside |
| --- | --- |
| [`docs/architecture.md`](docs/architecture.md) | System context, container view (web/worker/beat/relay), module map, data model + ER diagram, index rationale, request sequence diagrams, transactional outbox + Celery section, Idempotency-Key flow, optimizer cost model, search/geo, replica/consistency, concurrency, security, performance, testing, decisions, glossary |
| [`docs/api-contract.md`](docs/api-contract.md) | Uniform response envelope, endpoint shapes, validation rules, error codes/statuses, async ingestion/confirm rules, Idempotency-Key contract, ID/database/replica contract |
| [`docs/deployment.md`](docs/deployment.md) | CI/deploy/release workflows, server bootstrap, `.env`, DNS/Caddy TLS, worker/beat/relay operations, broker/RabbitMQ swap, replica bring-up/promotion, maintenance schedule, rollback and troubleshooting |
| [`docs/performance.md`](docs/performance.md) | Benchmark methodology, full rate sweep, per-endpoint latencies, CPU/memory saturation analysis, caveats |

## Design decisions / engineering notes

- **Custom managers over repositories:** data access lives in `catalog/managers.py`; chains like `ShopPrice.objects.available().for_shops(ids).for_products(ids).lowest_per_product()` keep SQL close to the models and avoid a repository layer.
- **Postgres-first, SQLite-tested:** portable schema + a vendor-guarded PostgreSQL migration (PostGIS/pgvector/pg_trgm/UUIDv7/triggers/INCLUDE index) gives strong production semantics while keeping unit tests migration-friendly.
- **Async replica with safe fallback:** discovery reads offload to the standby; writes never do, and connection errors retry once on primary. The benchmark showed the replica becoming the hottest CPU container — read scaling is real, not theoretical.
- **Privacy-first ingestion by construction:** raw uploads stay in request memory (pre-parse body cap; never persisted), only redacted item dicts are stored, and confirm is concurrency-safe with one-time commit markers.
- **Measured, documented performance:** results come from a k6 workload plus CPU/memory sampling run locally (harness intentionally not distributed); claims in the docs are tied to recorded evidence in `docs/performance.md`.
- **Transactional outbox + Celery, not dual writes:** the domain row (job/shop) and its outbox event commit in one database transaction; a relay dispatches outside the transaction, retries with `2^attempts` backoff and dead-letters after 5 attempts. Redis DB 1 is the zero-extra-service default broker; `CELERY_BROKER_URL` swaps to RabbitMQ without code changes (Redis-only `visibility_timeout` is omitted automatically). Local/test default to eager inline delivery so the suite and runserver need no broker.
- **Idempotency-Key as a reusable primitive:** generic operation-scoped records (`scope`, `key`, request SHA-256, stored 2xx response, expiry) in the same transaction as business writes; replay returns the stored response with `Idempotency-Replayed: true`, conflicts/in-progress return 409 with dedicated codes. Applied to the three important write endpoints; the same table/mixin extends to future order/stock/payment-style APIs (none exist here).
- **Uniform response envelope:** every `/api/v1` response uses `{"success", "data", "error", "meta"}` from one helper (`api/responses.py`) so clients parse one shape for success and all error families; endpoint payloads live unchanged under `data`, health probes stay plain. The trade-off is a breaking 0.x shape change from the earlier flat bodies.
- **Deterministic tests:** no external services in the default suite; fakes for Redis/Meili and a closed OSRM path; outbox/task tests patch dispatch and pass explicit timestamps; PostgreSQL integration tests are explicit opt-in.

## Status and limitations

- Synthetic pilot dataset only: 150 staples, 10 shops, 1500 deterministic prices (`catalog/pilot_seed.json` holds stable UUIDv7 IDs). No real merchant data.
- Auth is the MVP `X-Admin-Token` operator gate plus internal demo submitter for ingestion; no phone/OTP auth, no rate limiting/throttling yet. `GET /api/v1/ingest/jobs/{job_id}` relies on UUID capability semantics.
- Ingestion validation, catalog matching and persistence run in a Celery worker after the request stages redacted candidates and commits a pending job + outbox event. The deterministic extractor (JSON/transcript parsing) still runs in the request because raw upload bytes are never persisted; a future ASR/OCR adapter would need a private upload-storage step. Live Gemini/Whisper adapters are not implemented. Transient worker errors retry 3 times with backoff; a job left `processing` is re-runnable on redelivery and is marked failed by the retention purge once older than `INGEST_STUCK_MINUTES` (15). Redis/worker delivery is at-least-once: tasks are idempotent; outbox rows are retained 7 days (published) / 30 days (dead-lettered).
- Background processing was verified with deterministic unit tests (patched dispatch, eager mode), `manage.py check`, migrations check and `docker compose config`; no live Redis broker, Celery worker/beat/relay or RabbitMQ instance was run in this pass.
- Idempotency records replay for `IDEMPOTENCY_TTL_HOURS` (24) and are purged hourly; a client retry after expiry executes again. In-progress leases older than `IDEMPOTENCY_LOCK_TIMEOUT_SECONDS` (60) may be taken over by the same request. Multipart uploads and the read-only endpoints are not wrapped (uploads can be extended later using a file hash). Records are for retry safety, not authentication or payment capture; no payments/orders/stock exist in this project.
- Meilisearch and Redis GEO are opt-in derived read indexes (defaults off); OSRM is opt-in with Haversine fallback. No automated dependency vulnerability scan/lockfile yet.
- PostgreSQL integration tests (7) and the benchmark harness are not part of CI (the harness is not distributed); benchmark numbers come from a shared 8-logical-CPU developer host with k6 co-located and predate the worker/beat/relay containers, so treat them as indicative, not a production SLA.
- Repository is prepared for portfolio review; nothing has been deployed or hosted yet — deploy/release workflows run via GitHub Actions when configured.

**Roadmap:** real phone/OTP auth and per-user authorization; live transcription/extraction adapters behind the worker pipeline; managed RabbitMQ / HA broker option and outbox relay metrics/alerts; idempotency wrappers for future order/stock/payment-style APIs; Redis-backed rate-limit state; PgBouncer and Patroni-style failover, multiple read replicas; nearby-price materialization/vector search using the existing `VECTOR(768)` + HNSW schema; dependency scanning/lockfile, richer metrics/tracing, OpenAPI export, and API versioning policy. Frontend/PWA is out of scope.
