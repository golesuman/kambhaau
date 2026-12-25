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
- **Nearby shop discovery** (PostGIS `GEOGRAPHY(Point,4326)` + GIST index; Redis GEO opt-in)
- **Basket landed-cost optimization** — complete single-mart ranking, partial
  options (max 5, never mixed with complete), best 2-stop split with savings math
- **Voice/photo ingestion** — deterministic local extractor, PII redaction,
  accepted uploads held in memory (never persisted by the app), over-sized
  request bodies rejected from Content-Length before parsing, 1-tap
  confirmation with idempotent replay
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

Services (`services/`) are either pure domain modules — landed-cost math and
routing injection (`optimizer`), scoring helpers (`search_service`),
deterministic matching (`matcher`), PII redaction (`privacy`) — optional
HTTP/Redis clients (`osrm_client`, `geo`, `meili`), or ingestion orchestration
(`ingest`, `job_store`) that by design uses model managers/querysets directly
for its transactional `IngestionJob`/`ShopPrice`/`User` work (there is no
repository layer). Views are thin: validate → call a manager/service →
serialize.

## Quickstart (uv, no Docker needed)

```sh
cd kambhaau-django
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements-dev.txt   # runtime + test tooling

# 1. Tests (SQLite in-memory, no external services)
DJANGO_SETTINGS_MODULE=config.settings.test .venv/bin/python -m pytest -q

# 2. Local dev server on SQLite (manage.py defaults to config.settings.local)
#    Local settings fail closed: pick ONE explicit opt-in before running:
#      export ALLOW_INSECURE_DEV=true          # dev-only shortcuts (see below)
#    or export DJANGO_SECRET_KEY="$(openssl rand -hex 32)"
export ALLOW_INSECURE_DEV=true
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py migrate
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py seed_staples
DJANGO_DB_ENGINE=django.db.backends.sqlite3 .venv/bin/python manage.py runserver 127.0.0.1:8000
curl http://127.0.0.1:8000/health
curl 'http://127.0.0.1:8000/api/v1/search?q=chaamal&limit=5'
```

Local settings default to `DEBUG=True` but **not** to insecure mode: without
`DJANGO_SECRET_KEY` or an explicit `ALLOW_INSECURE_DEV=true`, `manage.py` exits
with an instructive `RuntimeError`. `ALLOW_INSECURE_DEV=true` is the only mode
that enables the dev `SECRET_KEY` fallback, JSON fake uploads, and tokenless
admin writes when `ADMIN_TOKEN` is unset. Local settings are never used by
`config.wsgi`/`config.asgi` or the container image. `requirements.txt` holds
runtime dependencies only; `requirements-dev.txt` adds pytest tooling and
`python-semantic-release` (release automation).

Against a local PostgreSQL with the ops image/extension set, omit
`DJANGO_DB_ENGINE` (defaults: `POSTGRES_HOST=localhost`, user/db/password
`kambhaau`, port 5432): `python manage.py migrate && python manage.py seed_staples`.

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
docker compose --env-file .env.example config --quiet                  # validate only
docker compose --env-file .env.example --profile replica config --quiet
docker compose --env-file .env.example --profile caddy config --quiet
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
| `base.py` | imported by all | Apps, middleware, DB builder (`build_databases`), DRF JSON-only config + error handler, CORS, runtime knobs, logging. Never sets a usable `SECRET_KEY`. Locked domain constants live in `services/optimizer.py` (travel rates/cap) and `services/matcher.py` (match threshold/embedding dim). |
| `local.py` | `manage.py` default | `DEBUG=True` by default, hosts `localhost,127.0.0.1`, console logging, `ALLOW_INSECURE_DEV=False` by default (fail closed: set `DJANGO_SECRET_KEY` or explicitly opt in with `ALLOW_INSECURE_DEV=true`). Always single-database: strips any replica alias and installs no router. |
| `test.py` | pytest (`pyproject.toml`) | `DEBUG=False`, fixed test key, SQLite `:memory:`, `ALLOW_INSECURE_DEV=True`, pinned knobs, search cache TTL `0` (tests enable it explicitly with `override_settings`/`settings`). Single database, no router. |
| `production.py` | `config.wsgi`, `config.asgi`, container | `DEBUG=False`, `ALLOW_INSECURE_DEV=False` forced; requires `DJANGO_SECRET_KEY` (≥32 chars) and `ADMIN_TOKEN` (≥16 chars), both rejecting placeholder markers (`change-me`, `dev-only`, `example`, `insecure`, `todo`, …); requires `DJANGO_ALLOWED_HOSTS` (rejects empty or `*`); secure TLS/HSTS/cookie defaults driven by env; installs `PrimaryReplicaRouter` only when a replica alias exists. |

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
| `DJANGO_SECRET_KEY` | required (no default) | ≥32 chars outside dev; placeholder markers rejected in production; local dev `SECRET_KEY` fallback only when `ALLOW_INSECURE_DEV=true` |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` (local); required in production | comma list; production rejects empty or `*`; include `127.0.0.1,localhost` for container/loopback probes |
| `DJANGO_DEBUG` | `True` local / `False` else | production forces `False` |
| `ALLOW_INSECURE_DEV` | `False` everywhere by default (explicit opt-in; test settings force `True`) | enables JSON/octet-stream fake uploads, tokenless admin writes when `ADMIN_TOKEN` unset, and local dev `SECRET_KEY` fallback; production forces off |
| `ADMIN_TOKEN` | empty | `X-Admin-Token` gate; unset ⇒ 503 outside dev; production requires ≥16 chars with no placeholder markers |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | comma list; methods GET/POST/OPTIONS, headers Content-Type/X-Admin-Token, credentials off |
| `POSTGRES_HOST` / `POSTGRES_PORT` / `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | `localhost` / `5432` / `kambhaau` / `kambhaau` / `kambhaau` | primary connection |
| `POSTGRES_HOST_PORT` | `5432` | Compose loopback port only |
| `POSTGRES_REPLICA_HOST` / `POSTGRES_REPLICA_PORT` / `POSTGRES_REPLICA_DB` / `POSTGRES_REPLICA_USER` / `POSTGRES_REPLICA_PASSWORD` | unset / `5432` / primary values | setting `POSTGRES_REPLICA_HOST` adds the `replica` alias (production only) |
| `POSTGRES_REPLICA_HOST_PORT` | `5433` | Compose loopback port for the demo standby |
| `POSTGRES_REPLICATION_USER` / `POSTGRES_REPLICATION_PASSWORD` | `replicator` / required in Compose | streaming replication role created on first primary init; password must not contain `:` or newlines |
| `ENABLE_REPLICA` | `0` | read by `scripts/deploy.sh` (env or server `.env`) to add `--profile replica` |
| `DB_POOL_ENABLED` / `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `DB_POOL_TIMEOUT_SECONDS` | `true` / 5 / 5 / 30 | psycopg3 pool (`psycopg[binary,pool]`) per connection alias/worker; when enabled, `CONN_MAX_AGE` is forced to `0` because Django's psycopg pool rejects persistent connections |
| `DB_REPLICA_POOL_SIZE` / `DB_REPLICA_MAX_OVERFLOW` | primary values | pool for the replica alias |
| `CONN_MAX_AGE` | `60` | seconds; honoured only when `DB_POOL_ENABLED=false` (ignored/forced to `0` with pooling) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis GEO index when enabled |
| `GEO_BACKEND` | `postgres` | `postgres` (PostGIS) or `redis` (derived GEO index, fallback to PostGIS) |
| `REDIS_GEO_KEY` / `REDIS_GEO_TIMEOUT_SECONDS` | `kambhaau:shops:geo` / `0.2` | Redis GEO key + timeout |
| `SEARCH_BACKEND` | `postgres` | `postgres` or `meilisearch` (derived index, fallback to Postgres) |
| `MEILI_URL` / `MEILI_MASTER_KEY` / `MEILI_TIMEOUT_SECONDS` | `http://meilisearch:7700` / dev placeholder / `3.0` | Meilisearch client |
| `SEARCH_CACHE_TTL_SECONDS` | `15` | in-process search cache; `0` disables |
| `ROUTING_PROVIDER` | `haversine` | `haversine` or `osrm` |
| `OSRM_BASE_URL` / `OSRM_TIMEOUT_SECONDS` | `http://localhost:5000` / `3.0` | OSRM client |
| `STALENESS_DAYS` / `DEFAULT_RADIUS_KM` | `14` / `3.0` | freshness badge window; search default radius |
| `MAX_UPLOAD_BYTES` | `10000000` | per-file upload cap; 413 above this (checked in-view after parsing) |
| `MAX_REQUEST_BODY_BYTES` | `MAX_UPLOAD_BYTES + 65536` | request-body cap enforced by `PayloadTooLargeMiddleware` from `Content-Length` before parsing/upload handlers; 413 envelope. `FILE_UPLOAD_MAX_MEMORY_SIZE` equals this cap so accepted bodies stay in memory |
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
ALLOW_INSECURE_DEV=true DJANGO_SETTINGS_MODULE=config.settings.local .venv/bin/python manage.py check
DJANGO_SETTINGS_MODULE=config.settings.production \
  DJANGO_SECRET_KEY=ci-only-secret-key-0123456789abcdef0123456789abcdef \
  ADMIN_TOKEN=ci-only-admin-token-0123456789abcdef \
  DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1 SECURE_SSL_REDIRECT=false \
  .venv/bin/python manage.py check
```

The suite uses `pytest-django`, in-memory SQLite, real model rows created via
factories in `tests/conftest.py`, a fake Redis GEO client, a fake Meilisearch
client, and a loopback-closed OSRM port — no external services or network.

### PostgreSQL integration tests (opt-in, not run by default)

`tests/integration/` holds opt-in `@pytest.mark.integration` tests for the
PostgreSQL-only paths: PostgreSQL schema objects (extensions, generated
`search_tsv`, `kambhaau_alias_text` scalar/NULL safety, GIN/trgm/HNSW/GIST
indexes, location trigger), prefix + trigram search, PostGIS nearby, basket
optimize through real PostgreSQL, and `seed_staples` real run counts
(`test_postgres.py`, primary-only — an autouse fixture disables the replica
router so this module behaves the same whether or not replica env is set). The
`@pytest.mark.replica` test (`test_replica.py`) checks `pg_stat_replication`
streaming, router-selected reads on the standby, and primary-only writes; it
needs a streaming standby. Everything is skipped unless `POSTGRES_HOST` (or
`INTEGRATION_DB=1`) is set together with the integration settings module.

Run the primary-only and replica suites separately:

```sh
# 1. Start the Compose primary (owner-run; pytest never starts Docker itself)
docker compose up -d postgres-primary redis

# 2. Primary-only integration tests (no replica; uses the same POSTGRES_*
#    credentials as Compose: POSTGRES_HOST=localhost, POSTGRES_DB/USER default
#    kambhaau, POSTGRES_PORT default 5432, POSTGRES_PASSWORD = value in .env)
POSTGRES_HOST=localhost POSTGRES_PASSWORD=<from .env> \
DJANGO_SETTINGS_MODULE=config.settings.integration \
  .venv/bin/python -m pytest -m "integration and not replica" -q

# 3. Optional replica test in a separate run (needs the streaming standby
#    published on host port 5433; sets POSTGRES_REPLICA_HOST so the router and
#    replica alias are installed):
docker compose --profile replica up -d postgres-replica
POSTGRES_HOST=localhost POSTGRES_PASSWORD=<from .env> \
POSTGRES_REPLICA_HOST=localhost POSTGRES_REPLICA_PORT=5433 \
DJANGO_SETTINGS_MODULE=config.settings.integration \
  .venv/bin/python -m pytest -m replica -q
```

(Plain `-m integration` runs both suites in one session; `test_postgres.py`
still ignores replica routing, so it remains valid with `POSTGRES_REPLICA_HOST`
set, but separate runs keep the primary-only and replica setups distinct.)

`config.settings.integration` wires Django to the real PostgreSQL primary from
the `POSTGRES_*` env (pytest-django creates a throwaway `test_<POSTGRES_DB>`
database; the Compose `kambhaau` superuser has CREATEDB) and installs
`PrimaryReplicaRouter` only when `POSTGRES_REPLICA_HOST` is set. Without the env
vars, the default `pytest -q` run reports every test in `tests/integration/` as
skipped with the reason.

## Releases (automated semantic versioning)

Releases use [**python-semantic-release**](https://python-semantic-release.readthedocs.io/)
(v9, configured under `[tool.semantic_release]` in `pyproject.toml`) — the
Python-native analogue of `release-it`: it derives the next semver from
Conventional Commits, bumps `project.version`, regenerates `CHANGELOG.md`,
commits, tags, and (in CI) publishes a GitHub Release automatically.

**How commits map to versions** (`commit_parser = "conventional"`,
`major_on_zero = false`, `allow_zero_version = true`, `tag_format = "v{version}"`,
`branch = main`):

| Commit since last tag | Bump |
| --- | --- |
| `fix(scope): …` or `perf(scope): …` | patch (`0.1.0` → `0.1.1`) |
| `feat(scope): …` | minor (`0.1.0` → `0.2.0`) |
| `feat!:` / `fix!:` / footer `BREAKING CHANGE: …` | major at ≥1.0; while `0.x` with `major_on_zero = false` it bumps **minor** (`0.1.0` → `0.2.0`), staying 0.x until you deliberately release 1.0 |
| `chore`, `docs`, `ci`, `test`, `refactor`, `build`, `style` only | no release |

**What `.github/workflows/release.yml` does** (push to `main` or **Actions →
Release → Run workflow**):

1. Checks out full history and tags (`actions/checkout@v4`, `fetch-depth: 0`)
   with `permissions: contents: write` and `GH_TOKEN=${{ secrets.GITHUB_TOKEN }}`.
2. Skips immediately when HEAD is already a `chore(release): …` commit (guard
   against a self-trigger loop; GitHub also suppresses events raised by
   `GITHUB_TOKEN`, the guard matters if you swap in a PAT).
3. Installs dev requirements and runs `semantic-release version` then
   `semantic-release publish`. `version` computes the next version, rewrites
   `pyproject.toml`, regenerates `CHANGELOG.md` (full-history `init` mode),
   commits `chore(release): vX.Y.Z`, creates tag `vX.Y.Z`, pushes commit+tag,
   and creates the **GitHub Release** for the tag with generated release notes.
   `publish` is a no-op here (`publish.dist_glob_patterns = []`; no Python
   distributions are built/uploaded — the release is the source snapshot).
4. Concurrency group `release` (`cancel-in-progress: false`) keeps releases
   serialized.

**Initial release:** the project starts at `0.1.0` with no tags. The first run
sees no previous tag and releases **v0.1.0** (changelog from the existing
history); later releases bump from that tag.

**Triggering:** merge to `main`, or **Actions → Release → Run workflow**
(`workflow_dispatch`). **`CHANGELOG.md` is not committed initially** — PSR
creates it on the first release run (and regenerates the complete changelog
each release because the workflow fetches all history). `pull_request` runs of
this workflow do not exist (it runs only on `main` push/dispatch).

**Branch protection note:** the default flow pushes the release commit and tag
directly to `main` using `GITHUB_TOKEN`. If `main` is protected, either allow
the Actions bot to bypass the branch-protection rules (or grant the workflow a
token/app with permission), or switch to a PR-based release flow outside this
scope. Locally the commits are made with your git identity; in CI the release
commit author is `github-actions[bot]`.

**Local dry run** (from a clone with an `origin` remote, since PSR resolves the
remote at config load; use `--print` to avoid any writes):

```sh
.venv/bin/semantic-release version --print      # next version, e.g. 0.1.0 / 0.2.0
.venv/bin/semantic-release version --print-tag  # e.g. v0.2.0
.venv/bin/semantic-release --noop -v version    # shows the would-be release notes/changelog
```

`semantic-release version --noop` never writes files, commits, tags, pushes, or
calls GitHub. `GH_TOKEN` is only needed for real pushes/GitHub API calls.

## Deployment

GitHub Actions (`ci.yml`, `release.yml`, `deploy.yml`), `Dockerfile`,
`docker-compose.yml`, `scripts/deploy.sh`, and the one-time
`scripts/server-bootstrap.sh` are included.
See [`docs/deployment.md`](docs/deployment.md) for the full runbook (repo setup,
SSH deploy key, server bootstrap, `.env`, DNS/Caddy HTTPS, secrets/vars table,
replica bring-up/promotion, rollback, troubleshooting).

**Status of this repository:** the deployment files were authored and validated
locally (YAML parse, `bash -n`, `docker compose config` for default/replica/caddy
profiles, `manage.py check` across settings). Unit/API tests are green on SQLite
(`.venv/bin/python -m pytest -q`); the real-PostgreSQL integration tests under
`tests/integration/` are provided and skipped by default — see "PostgreSQL
integration tests (opt-in, not run by default)" above to run them against the
Compose stack. Nothing was pushed, hosted, or SSHed.

## Status and limitations

- Synthetic pilot dataset only: 150 staples, 10 Lalitpur shops, 1500 deterministic
  prices (`catalog/pilot_seed.json` holds stable UUIDv7 IDs).
- Ingestion jobs are stored in the `ingestion_jobs` table, so any Gunicorn worker
  can read and confirm a job. Extraction still runs inline in the request process;
  there is no background queue/worker, so a crash mid-request can leave a
  `pending`/`processing` row. Retention is handled by `manage.py purge_ingest_jobs`
  (defaults `--older-than-days 14`, `--needs-review-days 30`): it marks stale
  pending/processing jobs failed, deletes failed/completed jobs older than the
  first window (completed jobs' prices live in `shop_prices`/`price_history`, so
  they survive), and deletes `needs_review` jobs older than the second window.
  Run it daily from cron, e.g.
  `0 3 * * * cd /opt/kambhaau-django && docker compose exec -T web python manage.py purge_ingest_jobs --older-than-days 14 --needs-review-days 30`.
  Accepted upload bodies pass through `PayloadTooLargeMiddleware` first: unsafe
  requests whose `Content-Length` exceeds `MAX_REQUEST_BODY_BYTES` are rejected
  with the 413 envelope before multipart parsing or upload handlers run.
  Passing bodies stay in memory (`FILE_UPLOAD_MAX_MEMORY_SIZE` equals the cap),
  and the app persists only redacted item dicts in `raw_extracted_json` (never
  raw bytes). Residual: requests without `Content-Length` (chunked transfer
  encoding) bypass the header gate — they are bounded by Django's
  `DATA_UPLOAD_MAX_MEMORY_SIZE` (mapped to 413 by `handler400`) and the in-view
  `MAX_UPLOAD_BYTES` check, and a large chunked multipart body may spool to a
  temporary file before that 413 (Django removes it after the request).
- Extraction always leaves non-failed jobs in `needs_review` (auto-matched items are
  pre-resolved but uncommitted). Confirmation commits prices, history and trust in
  one transaction, sets `committed_at`, and is an idempotent no-op on replay — even
  for fully auto-matched jobs.
- Jobs need a NOT NULL `user_id`; unauthenticated ingestion uses an internal demo
  submitter row (phone `0000000000`, role `shopper`). Confirm maps that submitter
  to `submitted_by=NULL` and skips its trust bump.
- Live AI transcription/extraction adapters are not implemented; the extractor is
  deterministic JSON/transcript parsing.
- No payments, POS, tax invoices, or IRD/CBMS scope.
- Meilisearch and Redis GEO are opt-in derived read indexes (defaults off);
  Meilisearch readiness is probed lazily per worker process. Measurements are in
  `docs/architecture.md` (ported optimizations) and `docs/performance.md`
  (scaled Docker Compose + streaming-replica k6 run: ~496 RPS max sustainable
  step, p95 211 ms, 0 errors).
- Auth is the MVP `X-Admin-Token` operator gate plus the demo submitter; real
  phone/OTP auth is future work.

More: [`docs/api-contract.md`](docs/api-contract.md) ·
[`docs/architecture.md`](docs/architecture.md) · [`docs/deployment.md`](docs/deployment.md) ·
[`docs/performance.md`](docs/performance.md)
