# KamBhaau — Django + DRF grocery price-discovery backend

> **सस्तो सामान, छोटो बाटो — सबैभन्दा कम कुल खर्च।**
> _Find the lowest total grocery cost near you — item prices + travel factored in._

KamBhaau is a backend-only, portfolio-grade Django 5.2 + Django REST Framework service for hyper-local grocery price discovery in Nepal. A shopper builds a bilingual (Nepali/English) basket and the API ranks nearby shops by **total landed cost** — item prices plus round-trip travel — and can find a cheaper two-stop split. It ships with deterministic ingestion, an optional async read replica, real database constraints, a measured benchmark documented in [`docs/performance.md`](docs/performance.md), and a deterministic test suite that needs no external services.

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
- **Privacy-first ingestion**: deterministic extractor, PII redaction, raw upload bytes never persisted, request body cap rejected before parsing, once-only transactional confirm with idempotent replay.
- **Optional streaming read replica** with production-only router and automatic primary fallback for connection errors.
- **Measured performance** (4 web containers + replica, k6): **496.1 req/s** max sustainable step, **p95 211.3 ms / p99 312.9 ms**, **0 errors**; CPU-bound with `postgres-replica` the hottest container.
- **174 passing tests** (7 opt-in PostgreSQL integration tests skipped by default), CI/deploy/release workflows included and locally validated.

**Tech stack**

| Layer | Tools |
| --- | --- |
| Runtime | Python 3.12, Django 5.2, Django REST Framework, Gunicorn 23 (sync workers) |
| Data | PostgreSQL 16, PostGIS, pg_trgm, pgvector, pg_uuidv7, psycopg 3 (`[binary,pool]`) |
| Optional services | Redis 7 (GEO read index), Meilisearch (search index), OSRM (routing) |
| Ops / CI | Docker, Docker Compose, Caddy 2 (optional TLS), GitHub Actions, python-semantic-release |
| Tests / perf | pytest, pytest-django, uv; k6 used for the benchmark |

## Architecture at a glance

```mermaid
flowchart LR
    Client["REST client / curl"] --> Caddy["Caddy 2 (optional profile)<br/>HTTPS + reverse proxy"]
    Client -.->|direct :8000 in Compose demo| Web
    Caddy --> Web["Django + DRF on Gunicorn :8000<br/>api · services · catalog · config"]
    Web --> PG[("PostgreSQL 16 primary<br/>PostGIS · pg_trgm · pgvector · pg_uuidv7")]
    PG -.->|async WAL streaming| Rep[("PostgreSQL streaming replica<br/>optional profile: replica")]
    Web -.->|discovery reads via router| Rep
    Web -.->|GEO_BACKEND=redis| Redis[("Redis 7<br/>optional GEO index")]
    Web -.->|SEARCH_BACKEND=meilisearch| Meili[("Meilisearch<br/>optional search")]
    Web -.->|ROUTING_PROVIDER=osrm| OSRM[("OSRM<br/>optional routing")]
```

- **`api/`** — thin DRF views, serializers, admin permission, body-cap middleware, error envelope.
- **`services/`** — pure optimizer/search scoring/matcher/privacy/cache plus timeout/fallback clients and ingestion orchestration.
- **`catalog/`** — six models, custom QuerySets/Managers (all data access), migrations, seed data, management commands.
- **`config/`** — settings package (`base/local/test/production/integration`), primary/replica router, URLs, WSGI/ASGI.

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

- Multipart upload checks: body cap from `Content-Length` rejected **before** parsing by middleware (413), then form/shop checks (422), file presence (422), MIME allowlist (415), per-file `MAX_UPLOAD_BYTES` (413). Accepted bodies stay in memory; raw bytes are never persisted or written to disk by the app.
- Deterministic extractor accepts JSON/transcript items; redacts phone, PAN, card-like and email tokens; matches against up to 500 products via SHA-256 hashed 768-dim embeddings with cosine ≥ 0.88. Every success ends in `needs_review`; jobs are rows in `ingestion_jobs` so any worker can read or confirm them. No background queue yet.
- Confirm is admin-gated and transactional: row lock + `committed_at` replay check + pre-write validation (`canonical_product_id`, shop rules) + atomic price upsert/history/trust bump + guarded update; concurrent confirms cannot double-commit. Write endpoints use fail-closed `X-Admin-Token` (503 when unset outside explicit dev opt-in, 403 on mismatch).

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

Local settings default to `DEBUG=True` but not to insecure mode: without `DJANGO_SECRET_KEY` or an explicit `ALLOW_INSECURE_DEV=true`, `manage.py` exits with an instructive `RuntimeError`. `ALLOW_INSECURE_DEV=true` enables the dev `SECRET_KEY` fallback, JSON fake uploads, and tokenless admin writes when `ADMIN_TOKEN` is unset; `local.py` is never used by WSGI/ASGI or the container. Against a local PostgreSQL with the ops image/extensions, omit `DJANGO_DB_ENGINE` (defaults: `POSTGRES_HOST=localhost`, user/db/password `kambhaau`, port 5432).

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

Services: `postgres-primary` (PostgreSQL 16 + PostGIS + pg_trgm + pgvector + pg_uuidv7), `redis`, `web` (Gunicorn, non-root, production settings). Optional profiles: `--profile replica` adds a streaming standby; `--profile caddy` adds the HTTPS reverse proxy. The `web` entrypoint runs migrations and warms optional derived read indexes once before Gunicorn starts.

## Settings split

Pick a settings module with `DJANGO_SETTINGS_MODULE` (`manage.py` defaults to `local`; WSGI/ASGI and the container default to `production`; pytest uses `test`; integration tests use `integration`).

| Module | Used by | Behaviour |
| --- | --- | --- |
| `base.py` | imported by all | Apps, middleware, `build_databases()`, DRF JSON-only + error handler, CORS, runtime knobs, logging, body/memory caps. Never sets a usable `SECRET_KEY`; locked domain constants live in `services/optimizer.py` / `services/matcher.py`. |
| `local.py` | `manage.py` default | `DEBUG=True` by default; localhost hosts; console logging; `ALLOW_INSECURE_DEV=False` by default (fail closed); strips any replica alias and never installs the router. |
| `test.py` | pytest | `DEBUG=False`, fixed test key, SQLite `:memory:`, `ALLOW_INSECURE_DEV=True`, pinned knobs, search cache TTL `0` (tests enable it explicitly), single database. |
| `integration.py` | Opt-in PostgreSQL tests | Real PostgreSQL primary from `POSTGRES_*`; same replica/router wiring as production when `POSTGRES_REPLICA_HOST` is set; psycopg pool disabled for pytest-django. |
| `production.py` | WSGI/ASGI, container | `DEBUG=False`, `ALLOW_INSECURE_DEV=False` forced; requires `DJANGO_SECRET_KEY` (≥32 chars) and `ADMIN_TOKEN` (≥16 chars) rejecting placeholder markers; requires non-empty `DJANGO_ALLOWED_HOSTS` without `*`; secure TLS/HSTS/cookie defaults from env; installs `PrimaryReplicaRouter` only when a replica alias exists. |

## API endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health`, `/api/v1/health` | Liveness: `{"status":"ok"}` |
| `GET` | `/api/v1/search` | Bilingual search (`q` 1–120, optional `lat`+`lng` together, `radius_km`, `limit` 1–20) |
| `GET` | `/api/v1/shops/nearby` | Active shops within radius, nearest first (`lat`, `lng`, `radius_km` ≤ 10) |
| `POST` | `/api/v1/shops` | Register a shop (admin gate); `201` |
| `POST` | `/api/v1/basket/optimize` | Complete ranking, partial options, best two-stop split |
| `POST` | `/api/v1/prices/manual` | Upsert prices + append history (admin gate) |
| `POST` | `/api/v1/ingest/voice` | Multipart voice note → inline job (`202`) |
| `POST` | `/api/v1/ingest/image` | Multipart receipt/shelf/list photo + `input_type` → inline job (`202`) |
| `GET` | `/api/v1/ingest/jobs/{job_id}` | Job status and items (`404` unknown/malformed) |
| `POST` | `/api/v1/ingest/jobs/{job_id}/confirm` | One-tap confirm (admin gate), idempotent replay, optional `shop_id` when job has none |

Errors always use the envelope `{"error": {"code", "message", "details"}}`. Codes: `unauthorized` 401, `forbidden` 403, `not_found` 404, `method_not_allowed` 405, `conflict` 409, `payload_too_large` 413, `unsupported_media_type` 415, `validation_failed` 422 (DRF validation/parse errors are mapped from 400 to 422), `service_unavailable` 503 (other statuses → `http_error`). Full shapes and rules: [`docs/api-contract.md`](docs/api-contract.md).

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
├── config/         settings/{base,local,test,production,integration}, routers, urls, wsgi/asgi
├── services/       optimizer, search_service, search_cache, matcher, privacy, ingest, job_store, geo, meili, osrm_client
├── tests/          174 unit/functional tests + tests/integration/ (7 opt-in PG tests)
├── docs/           architecture, api-contract, deployment, performance
├── ops/            api entrypoint, postgres Dockerfile/init/replica entrypoint
├── scripts/        deploy.sh, server-bootstrap.sh
├── Dockerfile / docker-compose.yml / Caddyfile
├── requirements.txt / requirements-dev.txt / pyproject.toml
└── .github/workflows/  ci.yml, deploy.yml, release.yml
```

## Testing

```sh
.venv/bin/python -m pytest -q                 # 174 passed, 7 skipped (181 collected)
.venv/bin/python -m pytest tests/test_api.py -q
DJANGO_SETTINGS_MODULE=config.settings.test .venv/bin/python manage.py check
ALLOW_INSECURE_DEV=true DJANGO_SETTINGS_MODULE=config.settings.local .venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=config.settings.production \
  DJANGO_SECRET_KEY=ci-only-secret-key-0123456789abcdef0123456789abcdef \
  ADMIN_TOKEN=ci-only-admin-token-0123456789abcdef \
  DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 SECURE_SSL_REDIRECT=false \
  .venv/bin/python manage.py check
```

The default suite uses pytest-django with in-memory SQLite, real rows from factories in `tests/conftest.py`, fake Redis GEO/Meili clients, a closed OSRM path and an autouse cache reset — no external services or network.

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
- **Retention cron:** `manage.py purge_ingest_jobs` marks stale `pending`/`processing` jobs failed, deletes failed/completed jobs older than `--older-than-days` (14) and `needs_review` jobs older than `--needs-review-days` (30); committed prices/history survive.

  ```cron
  0 3 * * * cd /opt/kambhaau-django && docker compose exec -T web python manage.py purge_ingest_jobs --older-than-days 14 --needs-review-days 30 >> /var/log/kambhaau-purge.log 2>&1
  ```
- **Full runbook** (repo setup, SSH key, server bootstrap, `.env`, DNS/TLS, secrets/vars, replica operations, rollback, troubleshooting): [`docs/deployment.md`](docs/deployment.md). **Status:** deployment files were authored and locally validated (YAML parse, `bash -n`, `docker compose config`, `manage.py check`); the repository is prepared for portfolio review, and deploys/releases run via GitHub Actions when their secrets/variables are configured.

## Docs index

| Document | What is inside |
| --- | --- |
| [`docs/architecture.md`](docs/architecture.md) | System context, container view, module map, data model + ER diagram, index rationale, request sequence diagrams, optimizer cost model, search/geo, replica/consistency, concurrency, security, performance, testing, decisions, glossary |
| [`docs/api-contract.md`](docs/api-contract.md) | Endpoint shapes, validation rules, error envelope and status codes, ingestion/confirm rules, ID/database/replica contract |
| [`docs/deployment.md`](docs/deployment.md) | CI/deploy/release workflows, server bootstrap, `.env`, DNS/Caddy TLS, replica bring-up/promotion, retention cron, rollback and troubleshooting |
| [`docs/performance.md`](docs/performance.md) | Benchmark methodology, full rate sweep, per-endpoint latencies, CPU/memory saturation analysis, caveats |

## Design decisions / engineering notes

- **Custom managers over repositories:** data access lives in `catalog/managers.py`; chains like `ShopPrice.objects.available().for_shops(ids).for_products(ids).lowest_per_product()` keep SQL close to the models and avoid a repository layer.
- **Postgres-first, SQLite-tested:** portable schema + a vendor-guarded PostgreSQL migration (PostGIS/pgvector/pg_trgm/UUIDv7/triggers/INCLUDE index) gives strong production semantics while keeping unit tests migration-friendly.
- **Async replica with safe fallback:** discovery reads offload to the standby; writes never do, and connection errors retry once on primary. The benchmark showed the replica becoming the hottest CPU container — read scaling is real, not theoretical.
- **Privacy-first ingestion by construction:** raw uploads stay in request memory (pre-parse body cap; never persisted), only redacted item dicts are stored, and confirm is concurrency-safe with one-time commit markers.
- **Measured, documented performance:** results come from a k6 workload plus CPU/memory sampling run locally (harness intentionally not distributed); claims in the docs are tied to recorded evidence in `docs/performance.md`.
- **Deterministic tests:** no external services in the default suite; fakes for Redis/Meili and a closed OSRM path; PostgreSQL integration tests are explicit opt-in.

## Status and limitations

- Synthetic pilot dataset only: 150 staples, 10 shops, 1500 deterministic prices (`catalog/pilot_seed.json` holds stable UUIDv7 IDs). No real merchant data.
- Auth is the MVP `X-Admin-Token` operator gate plus internal demo submitter for ingestion; no phone/OTP auth, no rate limiting/throttling yet. `GET /api/v1/ingest/jobs/{job_id}` relies on UUID capability semantics.
- Ingestion extraction runs inline in the request process (jobs are DB rows); there is no background queue/worker, so a crash mid-request can leave a stale `pending`/`processing` row (cleaned by `purge_ingest_jobs`). Live Gemini/Whisper adapters are not implemented.
- Meilisearch and Redis GEO are opt-in derived read indexes (defaults off); OSRM is opt-in with Haversine fallback. No automated dependency vulnerability scan/lockfile yet.
- PostgreSQL integration tests (7) and the benchmark harness are not part of CI (the harness is not distributed); benchmark numbers come from a shared 8-logical-CPU developer host with k6 co-located, so treat them as indicative, not a production SLA.
- Repository is prepared for portfolio review; nothing has been deployed or hosted yet — deploy/release workflows run via GitHub Actions when configured.

**Roadmap:** real phone/OTP auth and per-user authorization; live transcription/extraction adapters and Celery/ARQ workers; Redis-backed job/rate limit state; PgBouncer and Patroni-style failover, multiple read replicas; nearby-price materialization/vector search using the existing `VECTOR(768)` + HNSW schema; dependency scanning/lockfile, richer metrics/tracing, OpenAPI export, and API versioning policy. Frontend/PWA is out of scope.
