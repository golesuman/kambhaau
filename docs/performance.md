# Performance: scaled Compose + streaming replica load test

Measured on **2026-12-25** by running the checked-in harness
`perf/run-load.sh` against the real stack: four Gunicorn `web` containers
behind a round-robin Caddy ingress, a PostgreSQL 16 primary with a streaming
physical standby, and k6 v2.4.0 generating a mixed discovery/basket workload.
All figures below are from that run (`perf/results/rate-*.json`,
`perf/results/summary.txt`); nothing is extrapolated.

## Headline

| Metric | Result |
| --- | --- |
| **Max RPS (sustainable step)** | **496.1 req/s achieved at a 500 req/s target** (20 s step, 0 failed requests, 0 dropped iterations) |
| Latency at max sustainable step | **p50 20.3 ms, p95 211.3 ms, p99 312.9 ms** (overall) |
| Throughput ceiling | ~478–496 req/s across target steps 500–1500 |
| First saturated step | **750 req/s target**: 4,272 dropped iterations, achieved 480.3 req/s, p95 3,167.3 ms, p99 3,337.8 ms |
| Errors | `http_req_failed` **0.00%** at every step (0 failures across all sweep requests); all k6 checks passed |
| Web load distribution | web-1..4 served 15,234 / 15,511 / 15,437 / 15,275 request log lines (~24.8–25.2% each) |
| Replica evidence | `pg_stat_replication.state = streaming`; standby `pg_is_in_recovery = t`; after load the standby showed 5 pooled connections last running `ST_DWithin` and 19 last running `to_tsquery` |
| Topology | 4 × `web` (3 Gunicorn sync workers each = 12 workers) → Caddy round robin; Postgres 16 primary + streaming replica |

Interpretation: in this configuration the stack holds sub-30 ms p95 through
250 req/s, still completes every request at the 500 req/s target, and then
saturates — the server's achieved throughput plateaus near 480–496 req/s while
latency and k6 dropped iterations climb sharply. The 12 sync Gunicorn workers
are the concurrency limit; requests queue once they are all busy.

## Environment and topology

| Item | Value |
| --- | --- |
| Host | Linux 6.8.0-149-generic, x86_64; 8 logical CPUs (Intel i5-8265U @ 1.60 GHz, 4C/8T); 12 GB RAM (11.4 GiB) |
| Host load note | Shared developer machine; k6, Caddy, Postgres primary + standby, Redis, web containers and unrelated containers all ran on the same 8 logical CPUs |
| Docker / Compose | Docker 29.7.2; Docker Compose v5.5.0 |
| Load generator | k6 v2.4.0 (local binary, same host), `constant-arrival-rate` |
| App image | `kambhaau/web:local` built from this commit; Python 3.12, Django 5.2, Gunicorn 23.0.0 (`sync` workers) |
| Database | `kambhaau/postgres:16-pgvector-postgis` (PostgreSQL 16.16 + PostGIS + pgvector); primary `postgres-primary`, physical standby `postgres-replica` via `pg_basebackup -R`; default `max_connections=100` per node |
| Cache / search backends | `SEARCH_BACKEND=postgres`, `GEO_BACKEND=postgres` (defaults); Redis 7-alpine runs in the stack but is not on the read path for this run; no Meilisearch; per-worker 15 s in-process search cache (`SEARCH_CACHE_TTL_SECONDS=15`) |
| Ingress | Caddy 2-alpine, loopback `127.0.0.1:8080` → container `:80`, `perf/Caddyfile` with `reverse_proxy web:8000 { lb_policy round_robin }`, zstd/gzip encode |
| Web scaling | 4 containers (`--scale web=4`), fixed host ports removed in `docker-compose.perf.yml`; `GUNICORN_WORKERS=3` per container = 12 sync workers total |
| DB pools | Per worker and alias: `DB_POOL_SIZE=2`, `DB_MAX_OVERFLOW=1` → at most 3 primary + 3 replica connections per worker, i.e. ≤36 + ≤36 app connections in total. `CONN_MAX_AGE` is forced to `0` when the psycopg pool is enabled (Django's pool rejects persistent connections); `requirements.txt` installs `psycopg[binary,pool]` |
| Data | `python manage.py seed_staples`: 150 canonical products, 10 shops (`catalog/pilot_seed.json`); migrations run once before the sweep |
| Compose project | `kambhaau-django-perf` (dedicated; removed with volumes after the run) |
| Loopback ports | Caddy 8080, Postgres primary 25432, replica 25433, Redis 26379 |

```
k6 (127.0.0.1:8080)
      │  HTTP
      ▼
Caddy 2 (round_robin, perf/Caddyfile)
      │
      ├── web-1  Gunicorn 3 sync workers ─┐
      ├── web-2  Gunicorn 3 sync workers ─┤  primary pool → postgres-primary (read/write)
      ├── web-3  Gunicorn 3 sync workers ─┤  replica pool → postgres-replica (discovery reads, streaming standby)
      └── web-4  Gunicorn 3 sync workers ─┘
```

`ENABLE_REPLICA=1` and `POSTGRES_REPLICA_HOST=postgres-replica` were set in the
temporary `.env.perf`, so production settings installed the replica router and
`replica` database alias. Migrations/seeding ran on the primary before the
standby was attached.

## Load profile

`perf/load.js` uses one `constant-arrival-rate` scenario per step
(target `RATE`, `20s` duration, `gracefulStop: 10s`), preceded by a 5 s warm-up
at 50 req/s. Request mix (per iteration):

| Weight | Request | Notes |
| --- | --- | --- |
| 5% | `GET /health` | liveness |
| 20% | `GET /api/v1/search?q=<popular>&limit=10` | 12 popular terms incl. Nepali/Devanagari, served by the 15 s search cache |
| 20% | `GET /api/v1/search?q=<unique>&limit=10` | random query, defeats the cache |
| 25% | `GET /api/v1/search?q=...&lat=&lng=&radius_km=3&limit=10` | random coords in the Lalitpur pilot corridor; 60% popular term, 40% unique |
| 20% | `GET /api/v1/shops/nearby?lat=&lng=&radius_km=3` | PostGIS `ST_DWithin` path |
| 10% | `POST /api/v1/basket/optimize` | JSON; 3–5 seeded products, `travel_mode: "motorbike"`, `allow_split_stops: true`, radius 3 km |

Steps swept: **100, 250, 500, 750, 1000, 1250, 1500 req/s**, 20 s each with a
1 s pause between steps. The generator ran on the same 8 logical CPUs as the
stack, so at high targets its own CPU/VU limit also contributes to dropped
iterations; the achieved-throughput plateau is nonetheless visible from the
server's own 0% error rate and the per-container request counts.

## Results

From `python3 perf/summarize.py perf/results/rate-*.json`
(saved in `perf/results/summary.txt`):

| Target req/s | Achieved req/s | Failed % | Dropped iterations | p50 (ms) | p95 (ms) | p99 (ms) | Requests | Verdict |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 100 | 100.0 | 0.00 | 0 | 7.0 | 20.2 | 29.8 | 2,001 | under capacity |
| 250 | 250.0 | 0.00 | 0 | 6.6 | 16.6 | 23.8 | 5,001 | under capacity |
| **500** | **496.1** | **0.00** | **0** | **20.3** | **211.3** | **312.9** | **10,001** | **max sustainable step** |
| 750 | 480.3 | 0.00 | 4,272 | 1,080.0 | 3,167.3 | 3,337.8 | 10,728 | first saturated step |
| 1000 | 478.2 | 0.00 | 9,041 | 1,619.3 | 3,652.3 | 4,119.5 | 10,958 | saturated plateau |
| 1250 | 478.1 | 0.00 | 13,829 | 2,007.2 | 4,069.7 | 4,212.3 | 11,167 | saturated plateau |
| 1500 | 482.4 | 0.00 | 18,678 | 2,695.6 | 4,024.3 | 4,214.2 | 11,323 | saturated plateau |

Criterion used by `perf/summarize.py`: a step is *sustainable* when failed
requests ≤ 0.1% **and** k6 dropped no iterations (it injected the target rate);
*saturated* when iterations were dropped or failures exceeded 0.1%.

- **Max sustainable step: target 500 req/s → 496.1 req/s achieved, 0.00% failed,
  0 dropped, p50 20.3 ms, p95 211.3 ms, p99 312.9 ms.**
- **First saturated step: target 750 req/s → 480.3 req/s achieved, 4,272 dropped,
  p50 1,080.0 ms, p95 3,167.3 ms, p99 3,337.8 ms.**
- **Max achieved throughput in any step: 496.1 req/s** (target 500). Higher
  targets do not raise throughput; they only add queueing latency and dropped
  load. No request failed at any step (0 failures over all sweep steps).

### Per-endpoint latency at the max sustainable step (target 500 req/s)

Custom k6 trend metrics recorded in `perf/load.js`, milliseconds:

| Endpoint | p95 | p99 |
| --- | ---: | ---: |
| `health` | 196.7 | 254.5 |
| `search_cached` | 185.2 | 292.0 |
| `search_unique` | 210.6 | 306.7 |
| `search_geo` | 228.8 | 333.7 |
| `shops_nearby` | 203.4 | 300.1 |
| `basket_optimize` | 220.2 | 330.6 |

Even `/health` jumps to ~197 ms p95 at this step, which confirms the queueing
is at the shared Gunicorn worker pool / ingress rather than in one SQL path.

### Per-endpoint latency across all steps (ms, p95/p99)

| Target | health | search_cached | search_unique | search_geo | shops_nearby | basket_optimize |
| ---: | --- | --- | --- | --- | --- | --- |
| 100 | 4.0 / 5.1 | 14.4 / 26.0 | 18.6 / 24.7 | 23.2 / 33.8 | 8.6 / 9.7 | 27.9 / 33.6 |
| 250 | 3.5 / 4.8 | 9.5 / 16.3 | 12.4 / 20.1 | 20.2 / 27.4 | 6.5 / 10.4 | 21.0 / 39.0 |
| 500 | 196.7 / 254.5 | 185.2 / 292.0 | 210.6 / 306.7 | 228.8 / 333.7 | 203.4 / 300.1 | 220.2 / 330.6 |
| 750 | 3191.1 / 3306.9 | 3158.9 / 3317.0 | 3182.2 / 3337.6 | 3173.7 / 3352.3 | 3162.0 / 3320.2 | 3150.8 / 3372.3 |
| 1000 | 3663.6 / 4041.5 | 3585.3 / 4077.2 | 3705.0 / 4169.1 | 3641.9 / 4108.7 | 3618.5 / 4078.8 | 3742.7 / 4138.0 |
| 1250 | 4025.7 / 4185.9 | 4041.0 / 4193.3 | 4077.4 / 4213.1 | 4091.3 / 4215.9 | 4064.6 / 4210.1 | 4046.0 / 4224.9 |
| 1500 | 3995.5 / 4128.9 | 4013.2 / 4212.9 | 4052.2 / 4275.2 | 4035.5 / 4211.0 | 3996.5 / 4184.5 | 4017.7 / 4194.0 |

## Verification evidence from the run

- **Replica streaming and catch-up**: `pg_stat_replication.state=streaming`
  checked from the primary before traffic; standby reported
  `pg_last_wal_replay_lsn() = pg_last_wal_receive_lsn()` (`caught up=t`) and
  `pg_is_in_recovery() = t`.
- **Replica served reads**: after the sweep, querying `pg_stat_activity` on the
  standby showed 5 app connections whose last statement contained `ST_DWithin`
  (nearby shops) and 19 whose last statement contained `to_tsquery` (search).
  Before the load the probe likewise showed a `ST_DWithin` statement on the
  standby. This is a point-in-time snapshot of pooled backends' last query
  text, not a cumulative counter, but it confirms discovery reads reached the
  read-only standby while writes/migrations stayed on the primary.
- **Even ingress balancing**: request log lines per web container were
  `web-1: 15234`, `web-2: 15511`, `web-3: 15437`, `web-4: 15275` (total 61,457,
  ~24.8–25.2% each), matching the sweep total of 61,179 requests plus warm-up
  (50 req/s × 5 s) and startup probes.
- **Zero failures and zero check failures**: every step reported
  `http_req_failed 0.00%`; health/search/nearby/basket checks all passed
  (`basket_optimize: results key present` included).
- **Teardown**: the harness removed the `kambhaau-django-perf` containers,
  volumes and `.env.perf` on exit; host loopback ports 8080/25432/25433/26379
  are free again.

## Caveats and limitations

- **Small synthetic dataset**: 150 products / 10 shops from `seed_staples`, not
  the parent project's 20k-product benchmark. Search and basket queries still
  exercise the real PostgreSQL full-text/trigram, PostGIS and price-lookup
  SQL, but per-query data volume is much smaller; the 15 s in-process search
  cache also absorbs a large share of repeated popular queries.
- **Shared host / co-located generator**: k6, Caddy, both PostgreSQL nodes,
  Redis and all web containers ran on the same 8 logical CPUs of a developer
  laptop with unrelated containers also running. This is an indicative,
  reproducible smoke benchmark, not a dedicated-hardware capacity guarantee or
  a production sizing basis. In particular, the k6 generator competes for CPU
  and its dropped iterations at 750+ req/s reflect both server saturation and
  generator limits; the server-side throughput plateau (~478–496 req/s) and
  the uniform jump in `/health` latency confirm genuine server saturation.
- **Replica on the same host**: streaming replication is local (sub-ms lag);
  cross-host replication lag, network latency and failover behavior are not
  measured here. PgBouncer/Patroni are out of scope.
- **No write load during the sweep**: migrations and seeding ran before the
  standby attached and before traffic; ingestion, confirm, auth failure paths,
  and rate-limited/error responses are not exercised. Only GET discovery
  endpoints plus `basket/optimize` were measured.
- **Fixed concurrency**: 4 web containers × 3 sync workers, small per-worker
  pools (2+1). Worker/thread count, gthread/async workers, pool sizes, Caddy
  tuning, and Meilisearch/Redis GEO backends were not swept. Meilisearch and
  Redis GEO are opt-in and stay disabled by default (see
  `docs/architecture.md` for why).
- **Replica read split**: `pg_stat_activity` snapshot confirms reads hit the
  standby but does not quantify the primary/replica split per endpoint.
- **Short steps**: 20 s per rate step with a 5 s warm-up; no multi-hour soak
  or memory-growth test. Plain HTTP on loopback; no TLS handshake cost.

## Reproduce

```sh
# Default sweep: 4 web replicas, rates 100..1500 req/s, 20s per step
./perf/run-load.sh

# Customise (all optional)
RATES="250 500 750" STEP_DURATION=15 WEB_REPLICAS=4 ./perf/run-load.sh
KEEP_PERF=1 ./perf/run-load.sh          # keep stack + .env.perf for inspection

# Re-print the summary table from the saved k6 JSON files
python3 perf/summarize.py perf/results/rate-*.json
```

Requirements: Docker daemon, `k6` (on `PATH` or `~/.local/bin/k6`, override
with `K6_BIN`), `openssl`, `curl`, `python3`. The script refuses to start if a
tool is missing, generates random secrets into a mode-0600 `.env.perf`
redirecting Compose to loopback ports (Caddy `127.0.0.1:8080`, Postgres
25432, replica 25433, Redis 26379), waits for the replica to stream and catch
up, verifies `/health` through Caddy, probes replica-backed reads, runs the
warm-up and sweep, saves JSON + summary under `perf/results/` (gitignored),
and tears down the Compose project (`down -v`) plus `.env.perf` on exit. If you
keep the stack with `KEEP_PERF=1`, tear it down manually:

```sh
docker compose -p kambhaau-django-perf -f docker-compose.yml \
  -f docker-compose.perf.yml --env-file .env.perf \
  --profile replica --profile caddy down -v --remove-orphans
rm -f .env.perf
```

Harness files:

| File | Purpose |
| --- | --- |
| `docker-compose.perf.yml` | Compose override: host ports removed on `web` for scaling, Gunicorn workers and pool sizes, Caddy on `127.0.0.1:8080` with `perf/Caddyfile` |
| `perf/Caddyfile` | Plain-HTTP round-robin `reverse_proxy web:8000` |
| `perf/load.js` | k6 mixed workload (`constant-arrival-rate`, per-endpoint Trend metrics) |
| `perf/run-load.sh` | Pure-shell orchestration: env generation, stack bring-up, replica readiness, sweep, evidence, teardown |
| `perf/summarize.py` | Stdlib-only summariser for k6 `--summary-export` JSON |
