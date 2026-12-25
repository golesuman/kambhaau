# KamBhaau — Django + DRF backend

> **सस्तो सामान, छोटो बाटो — सबैभन्दा कम कुल खर्च।**
> _Find the lowest total grocery cost near you — item prices + travel factored in._

A backend-only, portfolio-ready Django 5.2 + Django REST Framework port of the
KamBhaau grocery price-discovery API. Shoppers build a bilingual (Nepali/English)
grocery list, then see which nearby mart or _kirana_ has the lowest **total
landed cost**:

```
total_landed_cost = sum(price × qty) + round_trip_km × travel_rate
```

- **Bilingual autocomplete** (`chaamal`, `chamal`, `चामल`, `jeera masino` find Jeera Masino Rice)
- **Nearby shop discovery** (PostGIS geometry + GIST index; Redis GEO opt-in)
- **Basket landed-cost optimization** — complete single-mart ranking, partial
  options (max 5, never mixed with complete), best 2-stop split with savings math
- **Voice/photo ingestion** — deterministic local extractor, PII redaction,
  immediate raw-upload purge, 1-tap confirmation with idempotent replay
- **Optional streaming read replica** — primary/replica router with automatic
  fallback; same-server demo via Compose profile `replica`, or a managed standby
  through env only
- **UTC ISO-8601 timestamps, NPR money numbers, UUIDv7 identifiers everywhere**

## Scope guardrail

- Price discovery and comparison **only** — no checkout, payments, POS, or tax invoices.
- No IRD / CBMS e-billing integrations or fiscal numbering.
- Raw uploaded voice/image files are deleted immediately after extraction; phone,
  PAN, card, and email-like tokens are redacted before persistence.
- No AI, OSRM, Redis, or Postgres calls are needed for the test suite.

## Architecture

```mermaid
graph TD
    Client[REST client] -->|GET/POST /api/v1/*| Web[Django + DRF<br/>Gunicorn :8000]
    Web --> Managers[Custom QuerySets / Managers<br/>catalog/managers.py]
    Web --> Services[Pure services<br/>optimizer · matcher · privacy · scoring · ingest]
    Managers --> PG[(PostgreSQL 16 primary<br/>PostGIS + pg_trgm + pgvector + pg_uuidv7)]
    PG -.->|WAL streaming, async| Replica[(PostgreSQL standby<br/>optional, profile: replica)]
    Managers -.->|reads: catalog read models<br/>automatic fallback to primary| Replica
    Managers -.->|optional derived indexes| Redis[(Redis 7<br/>GEO shop index)]
    Services -.->|optional| OSRM[OSRM :5000<br/>haversine fallback default]
    Services -.->|optional| Meili[Meilisearch<br/>opt-in search backend]
    Web -.->|optional profile: caddy| Caddy[Caddy HTTPS]
    Caddy --> Web
```

### Django way: custom managers own data access

Data access and fetch logic live in custom `QuerySet`s assigned via
`objects = XQuerySet.as_manager()` — read them as Django manager chains:

| Model | Manager / QuerySet | Chainable | Terminal |
| --- | --- | --- | --- |
| `User` | `UserQuerySet` | `merchants()`, `shoppers()` | `bump_trust(user_id)` (primary write) |
| `Shop` | `ShopQuerySet` | `active()`, `verified()` | `nearby(lat, lng, radius_km)`, `register(...)`, `rebuild_geo_index()` |
| `CanonicalProduct` | `CanonicalProductQuerySet` | `by_ids(ids)` | `search_candidates(q, limit)`, `search_ranked(q, limit)` |
| `ShopPrice` | `ShopPriceQuerySet` | `available()`, `for_shops(ids)`, `for_products(ids)`, `for_basket(...)` | `lowest_per_product()`, `bulk_upsert_with_history(entries)` |
| `PriceHistory` | `PriceHistoryQuerySet` | `for_shop_product(shop_id, product_id)` | — |
| `IngestionJob` | `IngestionJobQuerySet` | `for_user(user_id)` | — |

Examples:

```python
shops = Shop.objects.active().nearby(27.67, 85.32, 3.0)
ranked = CanonicalProduct.objects.search_ranked("chaamal", 20)
prices = ShopPrice.objects.for_basket(product_ids=ids, shop_ids=shop_ids).execute_or_fallback()
lowest = ShopPrice.objects.available().for_shops(near_ids).for_products(page_ids).lowest_per_product()
ShopPrice.objects.bulk_upsert_with_history(entries)
```

Services (`services/`) hold only pure domain rules: landed-cost math and routing
injection (`optimizer`), scoring helpers (`search_service`), deterministic
matching (`matcher`), PII redaction (`privacy`), inline ingestion (`ingest`),
plus the optional HTTP/Redis clients (`osrm_client`, `geo`, `meili`). Views are
thin: validate → call a manager/service → serialize.

## Quickstart (uv, no Docker needed)

```sh
cd kambhaau-django
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt

# 1. Tests (SQLite in-memory, no external services)
DJANGO_SETTINGS_MODULE=config.settings.test .venv/bin/python -m pytest -q

# 2. Local dev server on SQLite (manage.py defaults to config.settings.local)
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py migrate
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py seed_staples
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py runserver 0.0.0.0:8000
curl http://127.0.0.1:8000/health
curl 'http://127.0.0.1:8000/api/v1/search?q=chaamal&limit=5'
```

Local settings default to `DEBUG=True`, `ALLOW_INSECURE_DEV=True` (JSON fake
uploads and tokenless admin writes when `ADMIN_TOKEN` is unset), and a dev-only
`SECRET_KEY` when `DJANGO_SECRET_KEY` is unset. They are never used by
`config.wsgi`/`config.asgi` or the container image.

Against a local PostgreSQL with the ops image/extension set, omit
`DJANGO_DB_ENGINE` (defaults: `POSTGRES_HOST=localhost`, user/db/password
`kambhaau`, port 5432): `python manage.py migrate && python manage.py seed_staples`.

## Quickstart (Docker Compose, local demo)

```sh
cp .env.example .env
docker compose up -d --build
curl http://127.0.0.1:8000/health                # {"status": "ok"}
docker compose exec web python manage.py seed_staples
docker compose --env-file .env.example config --quiet                  # validate only
docker compose --env-file .env.example --profile replica config --quiet
```

Services: `postgres-primary` (PostgreSQL 16 + PostGIS + pg_trgm + pgvector +
pg_uuidv7), `redis`, `web` (Gunicorn, non-root, production settings). Optional
profiles: `--profile replica` adds a streaming standby; `--profile caddy` adds an
HTTPS reverse proxy. The entrypoint runs migrations and warms optional derived
read indexes once before Gunicorn starts.

## Settings split

`config/settings/` is a package; pick the module with `DJANGO_SETTINGS_MODULE`:

| Module | Used by | Behaviour |
| --- | --- | --- |
| `base.py` | imported by all | Apps, middleware, DB builder (`build_databases`), DRF JSON-only config + error handler, CORS, runtime knobs, locked cost constants, logging. Never sets a usable `SECRET_KEY`. |
| `local.py` | `manage.py` default | `DEBUG=True` by default, hosts `localhost,127.0.0.1`, console logging, `ALLOW_INSECURE_DEV=True` by default (secret fallback only in that mode). Always single-database: strips any replica alias and installs no router. |
| `test.py` | pytest (`pyproject.toml`) | `DEBUG=False`, fixed test key, SQLite `:memory:`, `ALLOW_INSECURE_DEV=True`, pinned knobs, search cache TTL `0` (tests enable it explicitly with `override_settings`/`settings`). Single database, no router. |
| `production.py` | `config.wsgi`, `config.asgi`, container | `DEBUG=False`, `ALLOW_INSECURE_DEV=False` forced, requires `DJANGO_SECRET_KEY` (≥32 chars, rejects `CHANGE-ME` placeholders), requires `DJANGO_ALLOWED_HOSTS` (rejects empty or `*`), secure TLS/HSTS/cookie defaults driven by env, installs `PrimaryReplicaRouter` only when a replica alias exists. |

`manage.py` default: `config.settings.local`. `wsgi.py`/`asgi.py` default:
`config.settings.production`. An explicit `DJANGO_SETTINGS_MODULE` always wins.

## API endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health`, `/api/v1/health` | Liveness: `{"status":"ok"}` |
| `GET` | `/api/v1/search` | Bilingual search (`q` 1–120, optional `lat`+`lng` together, `radius_km`, `limit` 1–20). `min_nearby_price_npr` is null without coordinates. |
| `GET` | `/api/v1/shops/nearby` | Active shops within radius, nearest first (`lat`, `lng`, `radius_km` ≤ 10). |
| `POST` | `/api/v1/shops` | Register a shop (admin gate). `201`. |
| `POST` | `/api/v1/basket/optimize` | Complete ranking, partial options, best 2-stop split. |
| `POST` | `/api/v1/prices/manual` | Upsert a list of prices + append history (admin gate). |
| `POST` | `/api/v1/ingest/voice` | Multipart voice note → inline job (`202`). |
| `POST` | `/api/v1/ingest/image` | Multipart receipt/shelf/list photo + `input_type` → inline job (`202`). |
| `GET` | `/api/v1/ingest/jobs/{job_id}` | Job status and items (`404` unknown). |
| `POST` | `/api/v1/ingest/jobs/{job_id}/confirm` | 1-tap confirm (admin gate); idempotent on completed jobs. |

Errors always use the envelope:

```json
{"error": {"code": "validation_failed", "message": "Request validation failed",
           "details": [{"field": "lat", "reason": "..."}]}}
```

Codes: `unauthorized` 401, `forbidden` 403, `not_found` 404, `method_not_allowed`
405, `conflict` 409, `payload_too_large` 413, `unsupported_media_type` 415,
`validation_failed` 422, `service_unavailable` 503 (other statuses → `http_error`).
DRF validation errors are mapped to **422** to preserve the original contract.

Full shapes and rules: [`docs/api-contract.md`](docs/api-contract.md).

### Landed-cost rules

- `walking`: Rs 0/km, candidate shops capped at **1.5 km**; `motorbike`: Rs 4.5/km;
  `public_transport`: **Rs 20 flat** round trip; `car`: Rs 18/km.
- Default routing is Haversine × 2 × 1.35 (`routing="haversine_fallback"`);
  `ROUTING_PROVIDER=osrm` tries OSRM with a timeout and falls back to the same formula.
- `best_split`: at most 2 shops (each may be partial) covering every item, items
  assigned to the cheaper stop; `savings_npr` = best complete single − split
  (0 when no complete single exists).
- `is_stale` when `verified_at` is older than `STALENESS_DAYS` (14).
- Admin gate (`X-Admin-Token`): fail-closed — 503 when `ADMIN_TOKEN` is unset
  (unless `ALLOW_INSECURE_DEV`), 403 on mismatch (constant-time compare).

## Replica (optional read scaling)

Write traffic always goes to the primary. In production with a replica
configured, the router sends discovery reads (`CanonicalProduct`, `Shop`,
`ShopPrice`, `PriceHistory`) to `replica`; the custom QuerySets retry once on the
primary on `OperationalError`/`InterfaceError`. Reads are asynchronous, so a
search or basket computed right after a write may miss that just-written price
for a moment — acceptable for discovery; confirm/search-after-write callers can
use `.using("default")` or rely on the fallback.

### Demo topology: same server via Compose profile

```sh
# fresh primary must initialise the replication role (first start only)
docker compose --profile replica up -d
# enable app reads from the standby in .env:
#   ENABLE_REPLICA=1
#   POSTGRES_REPLICA_HOST=postgres-replica
docker compose --profile replica up -d --build
docker compose exec postgres-primary \
  sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT client_addr, state, sync_state FROM pg_stat_replication;"'
```

What this is and is not:

- It **is** a real streaming physical standby created with `pg_basebackup -R`
  and a separate volume (`postgres_replica_data`), useful to exercise the router
  and failover runbook.
- It is **not** high availability: when colocated on one VPS a host failure
  takes both databases down.
- It is **not** a backup: a dropped table or bad migration replicates too.
- Replication is **asynchronous**; lag is expected to be milliseconds locally
  and must be monitored (see `docs/deployment.md`).

### Production: separate or managed PostgreSQL

Point the same env vars at a managed standby endpoint — **no code change**:

```
POSTGRES_HOST=primary.db.example      # direct primary endpoint (writes + migrations)
POSTGRES_REPLICA_HOST=replica.db.example
POSTGRES_REPLICA_PORT=5432
POSTGRES_REPLICA_DB=...                # optional; defaults to POSTGRES_DB
POSTGRES_REPLICA_USER=...              # optional; defaults to POSTGRES_USER
POSTGRES_REPLICA_PASSWORD=...          # optional; defaults to POSTGRES_PASSWORD
```

PgBouncer pooling, Patroni automatic failover, and managed promotion tooling
are explicitly out of scope for this repository.

## Environment variables

All settings are read from the environment (see `.env.example` for the local
Compose demo and `.env.production.example` for production placeholders).

| Variable | Default | Notes |
| --- | --- | --- |
| `DJANGO_SETTINGS_MODULE` | local via `manage.py`, production via wsgi/asgi/container | pick settings module |
| `DJANGO_SECRET_KEY` | required in production; dev fallback only in local when `ALLOW_INSECURE_DEV` | ≥32 chars in production; `CHANGE-ME` rejected |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` (local) | comma list; required in production, no `*`; include `127.0.0.1,localhost` for container/loopback probes |
| `DJANGO_DEBUG` | `True` local / `False` else | production forces `False` |
| `ALLOW_INSECURE_DEV` | `True` local, `False` base/production | JSON fake uploads + tokenless writes when `ADMIN_TOKEN` unset; production forces off |
| `ADMIN_TOKEN` | empty | `X-Admin-Token` gate; unset ⇒ 503 outside dev |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | comma list; methods GET/POST/OPTIONS, headers Content-Type/X-Admin-Token, credentials off |
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | `localhost` / `5432` / `kambhaau` / `kambhaau` / `kambhaau` | primary connection |
| `POSTGRES_HOST_PORT` | `5432` | Compose loopback port only |
| `POSTGRES_REPLICA_HOST` / `POSTGRES_REPLICA_PORT` / `POSTGRES_REPLICA_DB` / `POSTGRES_REPLICA_USER` / `POSTGRES_REPLICA_PASSWORD` | unset / `5432` / primary values | setting `POSTGRES_REPLICA_HOST` adds the `replica` alias (production only) |
| `POSTGRES_REPLICA_HOST_PORT` | `5433` | Compose loopback port for the demo standby |
| `POSTGRES_REPLICATION_USER` / `POSTGRES_REPLICATION_PASSWORD` | `replicator` / required in Compose | streaming replication role created on first primary init; password must not contain `:` or newlines |
| `ENABLE_REPLICA` | `0` | read by `scripts/deploy.sh` (env or server `.env`) to add `--profile replica` |
| `DB_POOL_ENABLED` / `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_TIMEOUT_SECONDS` | `true` / 5 / 5 / 30 | psycopg3 pool per connection alias/worker |
| `DB_REPLICA_POOL_SIZE` / `DB_REPLICA_MAX_OVERFLOW` | primary values | pool for the replica alias |
| `CONN_MAX_AGE` | `60` | seconds |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis GEO index when enabled |
| `GEO_BACKEND` | `postgres` | `postgres` (PostGIS) or `redis` (derived GEO index, fallback to PostGIS) |
| `REDIS_GEO_KEY` / `REDIS_GEO_TIMEOUT_SECONDS` | `kambhaau:shops:geo` / `0.2` | Redis GEO key + timeout |
| `SEARCH_BACKEND` | `postgres` | `postgres` or `meilisearch` (derived index, fallback to Postgres) |
| `MEILI_URL` / `MEILI_MASTER_KEY` / `MEILI_TIMEOUT_SECONDS` | `http://meilisearch:7700` / dev placeholder / `3.0` | Meilisearch client |
| `SEARCH_CACHE_TTL_SECONDS` | `15` | in-process search cache; `0` disables |
| `ROUTING_PROVIDER` | `haversine` | `haversine` or `osrm` |
| `OSRM_BASE_URL` / `OSRM_TIMEOUT_SECONDS` | `http://localhost:5000` / `3.0` | OSRM client |
| `STALENESS_DAYS` / `DEFAULT_RADIUS_KM` | `14` / `3.0` | freshness badge window; search default radius |
| `MAX_UPLOAD_BYTES` | `10000000` | 413 above this |
| `ALLOWED_AUDIO_TYPES` / `ALLOWED_IMAGE_TYPES` | webm/mp4/ogg/mpeg/wav; jpeg/png/webp/heic | MIME allowlists (415 otherwise) |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` | empty | optional; never required for startup or tests |
| `LOG_LEVEL` | `INFO` | root log level |
| `GUNICORN_WORKERS` | `3` | container worker count (each worker owns a DB pool) |
| `SECURE_SSL_REDIRECT` / `SECURE_HSTS_SECONDS` / `SECURE_HSTS_INCLUDE_SUBDOMAINS` / `SECURE_HSTS_PRELOAD` | `true` / `31536000` / `true` / `true` | production TLS defaults |

## Testing

```sh
.venv/bin/python -m pytest -q                 # full suite (pytest.ini points at config.settings.test)
.venv/bin/python -m pytest tests/test_api.py -q
DJANGO_SETTINGS_MODULE=config.settings.test .venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=config.settings.local .venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=config.settings.production \
  DJANGO_SECRET_KEY=ci-only-secret-key-0123456789abcdef0123456789abcdef \
  DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 SECURE_SSL_REDIRECT=false \
  .venv/bin/python manage.py check
```

The suite uses `pytest-django`, in-memory SQLite, real model rows created via
factories in `tests/conftest.py`, a fake Redis GEO client, a fake Meilisearch
client, and a loopback-closed OSRM port — no external services or network.

## Deployment

GitHub Actions (`ci.yml`, `deploy.yml`), `Dockerfile`, `docker-compose.yml`,
`scripts/deploy.sh`, and the one-time `scripts/server-bootstrap.sh` are included.
See [`docs/deployment.md`](docs/deployment.md) for the full runbook (repo setup,
SSH deploy key, server bootstrap, `.env`, DNS/Caddy HTTPS, secrets/vars table,
replica bring-up/promotion, rollback, troubleshooting).

**Status of this repository:** the deployment files were authored and validated
locally (YAML parse, `bash -n`, `docker compose config`, `docker compose
--profile replica config`). Nothing was pushed, hosted, or SSHed.

## Status and limitations

- Synthetic pilot dataset only: 150 staples, 10 Lalitpur shops, 1500 deterministic
  prices (`catalog/pilot_seed.json` holds stable UUIDv7 IDs).
- Jobs run inline in the API process using an in-process job store; there is no
  Celery worker. A restart loses pending in-memory jobs.
- A job whose items all auto-match is marked `completed` during extraction and
  confirmation is an idempotent no-op, so no prices are written for it (preserved
  from the original service; flagged as a follow-up).
- Live AI transcription/extraction adapters are not implemented; the extractor is
  deterministic JSON/transcript parsing.
- No payments, POS, tax invoices, or IRD/CBMS scope.
- Meilisearch and Redis GEO are opt-in derived read indexes (defaults off);
  measurements are in `docs/architecture.md`.
- Auth is the MVP `X-Admin-Token` operator gate plus a demo placeholder user; real
  phone/OTP auth is future work.

More: [`docs/api-contract.md`](docs/api-contract.md) ·
[`docs/architecture.md`](docs/architecture.md) · [`docs/deployment.md`](docs/deployment.md)
