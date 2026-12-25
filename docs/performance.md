# Performance: scaled Compose + streaming replica load test

Measured on **2026-12-25** by running the checked-in harness
`perf/run-load.sh` against the real stack: four Gunicorn `web` containers
behind a round-robin Caddy ingress, a PostgreSQL 16 primary with a streaming
physical standby, and k6 v2.4.0 generating a mixed discovery/basket workload.
All figures below are from that run (`perf/results/rate-*.json`,
`perf/results/summary.txt`, archived under `perf/results/full-sweep/`) plus a
targeted rerun with CPU/memory sampling (`perf/results/stats-*.csv`,
`perf/results/stats-summary.txt`); nothing is extrapolated.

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
| Bottleneck (measured) | **CPU, not memory**: host CPU 91.7% busy at 500 target and 94.9% at 750 (max interval 99.4–99.8%, load1 8–15); memory 7.7–8.0 GiB used of 11.4 GiB with 3.1–3.6 GiB still available and swap flat at 0.27 GiB. No container has CPU/memory limits; web containers average 0.8–0.9 core each, `postgres-replica` ~1.4 cores, and k6 + unrelated host work use ~2–2.3 cores outside the Compose project |

Interpretation: in this configuration the stack holds sub-30 ms p95 through
250 req/s, still completes every request at the 500 req/s target, and then
saturates — the server's achieved throughput plateaus near 480–496 req/s while
latency and k6 dropped iterations climb sharply. The 12 sync Gunicorn workers
cap concurrent request processing at 12, so once the host CPUs are saturated
(see [CPU and memory: measured saturation cause](#cpu-and-memory-measured-saturation-cause))
requests queue and latency climbs; the measured cause is host-wide CPU
contention, not a container CPU quota or memory pressure.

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

Even `/health` jumps to ~197 ms p95 at this step, which shows the queueing is
shared across the stack (CPU contention and worker/ingress queueing) rather
than in one SQL path.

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

## CPU and memory: measured saturation cause

`perf/stats.sh` was run around each of three steps (250 baseline, 500 knee,
750 saturated; 20 s each) on the same topology: every ~2 s it samples
`docker stats --no-stream` for all 8 project containers (`web-1..4`,
`postgres-primary-1`, `postgres-replica-1`, `redis-1`, `caddy-1`), plus
`/proc/stat`, `/proc/loadavg`, `/proc/meminfo`, top host processes via `ps`,
and one-time cgroup/HostConfig CPU/memory limits. Raw CSVs and the
`perf/summarize_stats.py` output are kept under `perf/results/` (gitignored).
Docker `stats` CPU% is percent of **one core** (100% = 1 core; 800% = all 8
logical CPUs on this host).

Sampled steps (same 0.00% failure rate as the full sweep):

| Target | Achieved req/s | Failed % | Dropped | p50 (ms) | p95 (ms) | p99 (ms) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 250 | 250.0 | 0.00 | 0 | 7.3 | 17.5 | 24.5 |
| 500 | 496.2 | 0.00 | 11 | 53.8 | 365.2 | 648.9 |
| 750 | 456.3 | 0.00 | 4,841 | 1,267.6 | 3,445.4 | 3,623.1 |

The ~496 req/s ceiling at the 500 target reproduces the unsampled sweep
(496.1 req/s, p95 211 ms, 0 dropped). The sampled run has slightly higher tail
latency and 11/10,000 dropped iterations at 500 because the `docker stats`
sampling itself and varying background host CPU load compete for the same 8
logical CPUs on this shared machine; under the strict zero-dropped criterion
the sampled run's only clean step is 250. The throughput ceiling and the
saturation cause are unchanged.

### Host CPU, load and memory

| Target | Host CPU busy (overall / avg interval / max interval) | Load1 avg / max | Memory used avg / max | Available min | Swap used |
| ---: | --- | --- | --- | --- | --- |
| 250 | 43.9% / 43.9% / 64.1% | 5.13 / 5.72 | 7.69 / 7.74 GiB | 3.67 GiB | 0.27 GiB (flat) |
| 500 | **91.7%** / 91.6% / **99.4%** | 8.11 / 9.26 | 7.70 / 7.77 GiB | 3.64 GiB | 0.27 GiB (flat) |
| 750 | **94.9%** / 94.7% / **99.8%** | 13.01 / 15.13 | 8.01 / 8.30 GiB | 3.11 GiB | 0.27 GiB (flat) |

The host has 8 logical CPUs and 11.4 GiB RAM (4 GiB swap). "Busy" comes from
the `/proc/stat` deltas between the first/last samples (overall) and
consecutive samples (avg/max interval). Swap usage was constant at 0.27 GiB
(~287 MB) in every sample of every step — baseline system usage, not growth —
and at least 3.1 GiB of RAM stayed available, so there was no memory pressure
or OOM.

### Per-container CPU and memory (Docker stats; 100% = one CPU core)

Average / max CPU% over the step samples; memory in MiB.

| Container | 250 avg CPU% | 500 avg / max CPU% | 750 avg / max CPU% | 500 mem avg / max | 750 mem avg / max |
| --- | ---: | ---: | ---: | ---: | ---: |
| web-1 | 29.8 | 82.4 / 108.9 | 84.2 / 132.4 | 165.2 / 167.4 | 171.1 / 182.3 |
| web-2 | 29.3 | 81.2 / 109.0 | 88.2 / 141.1 | 164.9 / 166.6 | 170.4 / 181.4 |
| web-3 | 30.2 | 86.2 / 116.6 | 86.8 / 137.9 | 165.1 / 167.3 | 170.0 / 181.2 |
| web-4 | 36.2 | 85.3 / 116.6 | 80.9 / 119.5 | 165.1 / 166.4 | 168.4 / 169.7 |
| postgres-replica-1 | 49.0 | **141.2 / 185.7** | **138.6 / 192.6** | 304.9 / 305.1 | 305.1 / 307.6 |
| postgres-primary-1 | 1.6 | 2.5 / 12.3 | 2.3 / 13.2 | 40.4 / 43.6 | 40.1 / 40.1 |
| caddy-1 | 31.2 | 56.7 / 70.8 | 47.9 / 61.5 | 33.8 / 39.3 | 122.1 / 170.7 |
| redis-1 | 1.2 | 1.9 / 6.8 | 1.8 / 6.4 | 4.1 / 4.1 | 4.3 / 6.6 |
| **sum of containers** | **208.6** (≈2.09 cores) | **537.4** avg / 646.6 max (≈5.37 / 6.47 cores) | **530.7** avg / 659.9 max (≈5.31 / 6.60 cores) | — | — |

The four web containers together averaged 335.1% (≈3.35 cores) at the 500
step and 340.1% (≈3.40 cores) at 750; `postgres-replica-1` was the hottest
single container at ~1.39–1.41 cores average (peaking at 1.86–1.93 cores),
while `postgres-primary-1` stayed idle (~0.02 cores) because reads route to
the replica. Caddy grew from ~34 MiB RSS at 500 to ~122 MiB average (171 MiB
max) at 750 as requests queued; still negligible.

### Are container CPU limits being hit? No

- `docker inspect`: every container has `NanoCpus=0`, `CpuQuota=0`,
  `CpuPeriod=0`, `Memory=0`, `MemorySwap=0` — `docker-compose.perf.yml` sets no
  `cpus`/`mem_limit`.
- cgroup v2: every container has `cpu.max = "max 100000"` (no bandwidth quota),
  `memory.max = "max"` (no memory limit), `cpuset.cpus.effective = 0-7`,
  matching host `nproc = 8`.
- So each container could use up to 8 cores before a cgroup limit stops it;
  the web containers averaged 0.81–0.88 core each and peaked at 1.09–1.17
  cores at the 500 target and 1.19–1.41 cores at 750. They were **not**
  throttled by a per-container CPU limit.
- Host-wide, `/proc/stat` shows 91.7% busy at 500 and 94.9% at 750, with
  run-queue load1 at 8.1–9.3 and 13.0–15.1 on 8 logical CPUs.

### Where the host CPU goes

Sum of project-container CPU% vs measured host capacity:

| Target | Project containers avg CPU% | Share of 8-core host | Host busy (overall) | Outside project containers | Approx. cores outside |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 250 | 208.6% (2.09 cores) | 26.1% | 43.9% | 17.8% | ~1.4 cores |
| 500 | 537.4% (5.37 cores) | 67.2% | 91.7% | 24.5% | ~2.0 cores |
| 750 | 530.7% (5.31 cores) | 66.3% | 94.9% | 28.5% | ~2.3 cores |

The remainder is k6 (running on the host, outside the Compose project) plus
other unrelated host processes/containers. `ps %CPU` is a lifetime average, so
it is only indicative: k6 peaked at 89.0% at the 500 step and 157.0% at 750,
and other host work was visible throughout (e.g. `opencode` ~15%,
`gnome-terminal` ~12%, and other containers such as the unrelated RabbitMQ
`beam.smp` appearing in samples).

### Conclusion: CPU-bound, not memory-bound

- **Memory is not the bottleneck**: host RAM used stayed at 7.7–8.0 GiB of
  11.4 GiB with 3.1–3.6 GiB still available; swap was flat at 0.27 GiB
  (baseline); the largest container RSS is `postgres-replica` at ~305 MiB; no
  memory limit exists or was approached; no OOM or container restart happened.
- **CPU is the bottleneck, at host level**: all 8 logical CPUs were
  effectively saturated — 91.7% busy at the 500 target, 94.9% at 750 (max
  interval 99.4–99.8%, run queue 8–15). The project's containers used
  ~5.3–5.4 cores: web Gunicorn containers ~3.35–3.40 cores total across four
  containers (~0.81–0.88 core each), **`postgres-replica` ~1.39–1.41 cores**
  (the hottest single container, peaking at 1.86–1.93), Caddy ~0.5–0.6, primary
  and Redis ~0.02 each. The remaining ~2.0–2.3 cores went to k6 and unrelated
  host processes/containers.
- Both the web tier **and** the read replica are doing real CPU work; the
  single hottest component is the PostgreSQL streaming standby, not a web
  container. The web containers have no CPU limits and stayed below one core
  on average each, so the earlier "12 sync workers alone" explanation is too
  simple: the 12 workers cap concurrent request handling and contribute to
  queueing, but measured saturation comes from the sum of web + replica +
  Caddy + co-located k6 + unrelated host CPU load exceeding these 8 logical
  CPUs. Moving k6 (and unrelated host workloads) off the host would free
  ~2–3 cores and likely raise the ceiling; on a dedicated 8-vCPU host the same
  stack should also do better.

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
  laptop with unrelated containers/processes also running. This is an
  indicative, reproducible smoke benchmark, not a dedicated-hardware capacity
  guarantee or a production sizing basis. Measured host CPU was already
  91.7% busy at 500 target and 94.9% at 750, of which ~2.0–2.3 cores were
  outside the Compose project (k6 plus unrelated host work), so the ceiling
  here is partly an artifact of the shared host and co-located generator.
- **Sampling overhead / run-to-run variance**: `COLLECT_STATS=1` adds a
  `docker stats --no-stream` call every ~2 s and extra host work; the sampled
  500 step therefore showed 11 dropped iterations and p95 365 ms / p99 649 ms
  versus the unsampled sweep's 0 dropped, p95 211 ms / p99 313 ms, while both
  runs hit the same ~496 req/s ceiling. `ps %CPU` in the stats output is a
  lifetime average (not instantaneous), so use the `/proc/stat` host CPU and
  Docker stats samples for quantitative claims.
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
  or memory-growth test. Swap stayed flat at its 0.27 GiB baseline and no
  memory pressure appeared in the sampled steps, but a soak could still reveal
  leaks (e.g. Caddy's RSS jump at 750 as requests queued). Plain HTTP on
  loopback; no TLS handshake cost.

## Reproduce

```sh
# Default sweep: 4 web replicas, rates 100..1500 req/s, 20s per step
./perf/run-load.sh

# Customise (all optional)
RATES="250 500 750" STEP_DURATION=15 WEB_REPLICAS=4 ./perf/run-load.sh
KEEP_PERF=1 ./perf/run-load.sh          # keep stack + .env.perf for inspection

# Targeted steps with container + host CPU/memory sampling every ~2s
# (writes perf/results/stats-<rate>-{containers,host,limits}.csv + stats-summary.txt)
COLLECT_STATS=1 RATES="250 500 750" STEP_DURATION=20 ./perf/run-load.sh

# Re-print summaries from the saved files
python3 perf/summarize.py perf/results/rate-*.json
python3 perf/summarize_stats.py perf/results/stats-500 perf/results/stats-750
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
| `perf/run-load.sh` | Pure-shell orchestration: env generation, stack bring-up, replica readiness, sweep, optional `COLLECT_STATS=1` sampling, evidence, teardown |
| `perf/summarize.py` | Stdlib-only summariser for k6 `--summary-export` JSON (`http_req_failed.value`, dropped iterations, per-endpoint p95/p99) |
| `perf/stats.sh` | Pure-shell background sampler until SIGTERM: `docker stats --no-stream` for all project containers, `/proc/stat`/loadavg/meminfo, top `ps` processes, cgroup/HostConfig limits |
| `perf/summarize_stats.py` | Stdlib-only parser for the `stats-*.csv` files: host CPU/load/memory and per-container CPU%/memory/limits |
