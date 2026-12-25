# CHANGELOG


## v0.2.0 (2026-12-25)

### Bug Fixes

- **api**: Fix integration envelope assertions, eager dispatch ordering and non-finite staging
  ([`f1a0740`](https://github.com/golesuman/kambhaau/commit/f1a074014b0ac8e46f1cdffb212a15fa271c85fa))

Unwrap the response envelope in opt-in PostgreSQL integration assertions, defer eager outbox
  dispatch inside IdempotentWriteMixin until the outer transaction commits, replace non-finite
  staged JSON numbers with a JSON-safe sentinel the worker rejects, expose Idempotency-Replayed via
  CORS, and correct envelope/chunked-upload docs.

- **outbox**: Harden eager dispatch, purge retention and idempotency guards
  ([`8188562`](https://github.com/golesuman/kambhaau/commit/8188562b81b7cd26bb45b733bf7e91ebcce91442))

Align local eager propagation with tests, catch eager relay failures after commit, enforce completed
  idempotency updates, restrict staged candidates to flat scalars, engage Idempotency-Key only on
  POST, age outbox retention by published_at/failed_at, force non-eager production, and make dedupe
  enqueue concurrency-safe.

### Features

- **outbox**: Add transactional outbox, Celery workers, idempotency and API envelope
  ([`e44805d`](https://github.com/golesuman/kambhaau/commit/e44805d81b494aa8e5d73237a39641231bcd852c))

Add the outbox app with a multi-relay safe claim/backoff/dead-letter relay and publish_outbox loop
  command; Celery app, queues, beat purges, worker tasks for async ingestion and Redis GEO sync, and
  worker/beat/relay Compose services. Uploads register a pending job plus outbox row in one
  transaction and the worker finishes extraction asynchronously (local/test eager default).

Add the idempotency app (IdempotencyRecord, claim/complete/purge, IdempotentWriteMixin) for
  Idempotency-Key replay on prices/manual, shops and ingest confirm, with typed StrEnum outcomes and
  frozen RelayCounts/AttemptResult/ClaimResult dataclasses.

Standardize every /api/v1 response on the success/data/error/meta envelope (health stays plain),
  store/replay the full envelope in idempotency records, and update tests (241 passed, 7 skipped)
  and docs.


## v0.1.0 (2026-12-25)

### Bug Fixes

- **backend**: Harden settings, persist ingest jobs in the database and commit prices exactly once
  ([`096ab4c`](https://github.com/golesuman/kambhaau/commit/096ab4cc52062f2c196ea621d9226538ae48ee5f))

- **db**: Require psycopg pool extra and force CONN_MAX_AGE=0 with pooling
  ([`89bd8a4`](https://github.com/golesuman/kambhaau/commit/89bd8a4d1dc8f95742516d086a34d27279528020))

- **geo**: Use valid redis GEOSEARCH syntax and sort hits by distance
  ([`a434398`](https://github.com/golesuman/kambhaau/commit/a4343980b1ce7c7cdf861adabec0967fdcf79301))

- **ingest**: Make confirm concurrency-safe and add job retention cleanup
  ([`9a630e2`](https://github.com/golesuman/kambhaau/commit/9a630e24b73f8dc2cecaa1a1054a879791225441))

- **ingest**: Reject oversized uploads before parsing and harden confirm and retention
  ([`52ee81e`](https://github.com/golesuman/kambhaau/commit/52ee81e91937926d97e328d65e24c6643433da33))

### Chores

- **test**: Remove duplicate quiet addopt from pytest config
  ([`2703eca`](https://github.com/golesuman/kambhaau/commit/2703ecaded33e670ce68fe77390bd1f80c4149f3))

### Continuous Integration

- **release**: Add automated semantic releases with python-semantic-release
  ([`4bf9cdc`](https://github.com/golesuman/kambhaau/commit/4bf9cdcf06530e7c46a9a50976e425166e1f38ef))

### Documentation

- Expand architecture guide with diagrams and portfolio README
  ([`fc5f1b3`](https://github.com/golesuman/kambhaau/commit/fc5f1b30b63b862502a2e8bee062a4d4aaf5064e))

### Features

- **backend**: Port KamBhaau price-discovery backend to Django and DRF
  ([`17643c8`](https://github.com/golesuman/kambhaau/commit/17643c85d510f83d2735ea994d3b3e8794a63416))

### Performance Improvements

- Add scaled compose load test harness with streaming replica evidence
  ([`485865c`](https://github.com/golesuman/kambhaau/commit/485865c8efbbcf31d869e5e8a86ed58d7e5a791d))

- Sample container and host CPU/memory during load steps
  ([`2bb8e23`](https://github.com/golesuman/kambhaau/commit/2bb8e23eb9fdeec2b272edcc09bceba73fdee977))
