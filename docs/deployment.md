# Deployment runbook

This repository ships the deployment files for a single-VPS Docker Compose
deployment with GitHub Actions CI/deploy workflows:

- `.github/workflows/ci.yml` — checks, tests, shell syntax, Compose validation
- `.github/workflows/release.yml` — python-semantic-release on push to `main` / manual dispatch
- `.github/workflows/deploy.yml` — SSH deploy on push to `main` / manual dispatch
- `scripts/server-bootstrap.sh` — one-time, idempotent server bootstrap (owner-run)
- `scripts/deploy.sh` — idempotent server-side deploy
- `Dockerfile`, `docker-compose.yml`, `Caddyfile`, `ops/postgres/*`
- `.env.example`, `.env.production.example` (background processing + idempotency knobs included)

> **Nothing was hosted, pushed, or SSHed when this repository was prepared.**
> Every command below is written for the owner to run.

## 1. Create the GitHub repository and push

From the developer machine (owner runs these manually):

```sh
cd kambhaau-django
git init -b main                 # already done if you received a local repo
git add .
git commit -m "Initial commit"
# create an empty repo named kambhaau-django on GitHub, then:
git remote add origin git@github.com:<owner>/kambhaau-django.git
git push -u origin main
```

`.gitignore` excludes `.env`, `.env.*` (except the two examples), `.venv/`,
`db.sqlite3`, caches, and `staticfiles/`. No secrets are committed.

## 2. Add the server SSH deploy key (read-only) to GitHub

`scripts/server-bootstrap.sh` creates an ed25519 key on the server at
`~<deploy-user>/.ssh/kambhaau_deploy` and prints its public key. Add that public
key in GitHub under **Repository → Settings → Deploy keys → Add deploy key**,
leave "Allow write access" unchecked. This key lets the server fetch `main`.

Separately, the GitHub Actions runner authenticates to the server with a
dedicated SSH key pair; the public half goes into the server's
`~<deploy-user>/.ssh/authorized_keys` (or your cloud provider's SSH key setting)
and the private half becomes the `SERVER_SSH_KEY` secret (step 6).

## 3. One-time server bootstrap via SSH from your machine

On a fresh Debian/Ubuntu VPS, as root (run once manually; it is idempotent):

```sh
ssh root@<SERVER_HOST>
# on the server:
apt-get update && apt-get install -y git curl ca-certificates openssl
git clone https://github.com/<owner>/kambhaau-django.git /root/kambhaau-bootstrap
cd /root/kambhaau-bootstrap
REPO_URL=git@github.com:<owner>/kambhaau-django.git \
APP_DIR=/opt/kambhaau-django \
DEPLOY_USER=ubuntu \
./scripts/server-bootstrap.sh
```

What it does:

1. `apt-get` installs `docker.io` (distro package only; no remote script is piped
   into a shell — if `docker.io` is unavailable the script fails with instructions
   to add Docker's apt repository manually), a Compose plugin (`docker-compose-v2`
   / `docker-compose-plugin` / `docker-compose`; hard fail if none installs),
   `git`, `openssl`, `openssh-client`, `ufw`; enables Docker.
2. `ufw` allows OpenSSH, 80/tcp, 443/tcp and enables the firewall.
3. Adds `DEPLOY_USER` to the `docker` group (log out/in for the group to apply).
4. Generates/keeps `~<DEPLOY_USER>/.ssh/kambhaau_deploy` and adds a
   `Host github.com` block with `IdentityFile` to `~<DEPLOY_USER>/.ssh/config`,
   then prints the public key. Re-runs keep the existing key.
5. Clones `REPO_URL` into `APP_DIR` when `APP_DIR/.git` is absent (re-runs skip).
6. If `APP_DIR/.env` is missing, copies `.env.production.example` → `.env`, sets
   `chmod 600` immediately (before any secret is written), and replaces
   `POSTGRES_PASSWORD`, `DJANGO_SECRET_KEY`, `ADMIN_TOKEN`, and
   `POSTGRES_REPLICATION_PASSWORD` with `openssl rand -hex` secrets. **An existing
   `.env` is never overwritten.**

If the clone step fails because the deploy key was not yet added to GitHub, add
the printed key and re-run the script (or `git clone` manually as `DEPLOY_USER`).

## 4. Fill the server `.env`

Edit `/opt/kambhaau-django/.env` and set at least:

- `DJANGO_ALLOWED_HOSTS=<your.domain>,127.0.0.1,localhost` (keep `127.0.0.1`
  and `localhost` so container and deploy health probes pass)
- `CORS_ORIGINS=https://<your.domain>` (or your frontend origin)
- `CADDY_DOMAIN=<your.domain>`, `CADDY_EMAIL=<you@example.com>`
- keep `DJANGO_SECRET_KEY`, `ADMIN_TOKEN`, `POSTGRES_PASSWORD`,
  `POSTGRES_REPLICATION_PASSWORD` from bootstrap (store them in your password
  manager; the `CHANGE-ME` prefix is rejected by production settings if left in)
- optional: `ENABLE_REPLICA=1` and `POSTGRES_REPLICA_HOST=postgres-replica` for
  the demo read replica (see "Read replica operations" below)
- background defaults from `.env.production.example` work unchanged in Compose:
  `CELERY_BROKER_URL=redis://redis:6379/1`, `CELERY_TASK_ALWAYS_EAGER=false`,
  `CELERY_WORKER_CONCURRENCY=2`, `OUTBOX_*` retry/retention knobs,
  `INGEST_STUCK_MINUTES=15`, `IDEMPOTENCY_TTL_HOURS=24`,
  `IDEMPOTENCY_LOCK_TIMEOUT_SECONDS=60`. To use RabbitMQ instead of Redis as the
  Celery broker set `CELERY_BROKER_URL=amqp://<user>:<password>@<host>:5672//`
  (see "Background processing: worker, beat and relay" below)

`chmod 600 .env` (bootstrap already does this before filling secrets). The file
is gitignored and untracked, so checking out a deploy SHA never touches it.
Never commit `.env`. Production settings reject placeholder values for
`DJANGO_SECRET_KEY`, `ADMIN_TOKEN` (and require the token ≥16 chars).

## 5. DNS, firewall, and Caddy HTTPS

- Create a DNS **A** record for `<your.domain>` pointing at the server's public IP.
- Allow inbound 80/443 (and your SSH port) in the cloud provider's firewall/security
  group (ufw is already configured by bootstrap).
- Start the optional TLS proxy once DNS resolves:

  ```sh
  cd /opt/kambhaau-django
  docker compose --profile caddy up -d --build
  ```

  Caddy reads `CADDY_DOMAIN` / `CADDY_EMAIL`, obtains a Let's Encrypt certificate
  automatically for a public DNS name, and proxies `/health` and `/api/*` to
  `web:8000`. With `CADDY_DOMAIN=localhost` it serves plain HTTP without ACME.

- Production settings default `SECURE_SSL_REDIRECT=true` and treat
  `X-Forwarded-Proto: https` (set by Caddy) as secure. If you terminate TLS
  elsewhere or test without TLS, set `SECURE_SSL_REDIRECT=false` in `.env`.

## 6. GitHub Secrets and Variables

Configure under **Repository → Settings → Secrets and variables → Actions**.
Create an Environment named `production` (used by `deploy.yml`) and scope the
secrets/variables there if you prefer. Values are never printed by the workflow.

| Kind | Name | Required | Used for |
| --- | --- | --- | --- |
| Secret | `SERVER_HOST` | yes | server hostname/IP for SSH |
| Secret | `SERVER_USER` | yes | SSH deploy user (needs docker access) |
| Secret | `SERVER_SSH_KEY` | yes | private SSH key (written to `$RUNNER_TEMP/deploy_key`, mode 600, removed on exit) |
| Secret | `SERVER_KNOWN_HOSTS` | yes | pinned server host key line(s) in `known_hosts` format; written to `~/.ssh/known_hosts` (mode 600) |
| Secret | `SERVER_PORT` | no | SSH port; defaults to `22`; non-22 entries in `SERVER_KNOWN_HOSTS` use `[host]:port` format |
| Variable | `APP_URL` | recommended | `environment.url` and public `GET <APP_URL>/health` check; skipped with a notice when unset |
| Variable | `APP_DIR` | no | checkout path; defaults to `/opt/kambhaau-django`; must be an absolute path without spaces |

`deploy.yml` validates that the required secrets are non-empty and emits a clear
`::error::Missing required secret: ...` message before attempting SSH. There is
**no TOFU**: host keys are never fetched or scanned at deploy time; the workflow
writes `SERVER_KNOWN_HOSTS` to `~/.ssh/known_hosts` and enforces
`StrictHostKeyChecking=yes`.

Gates and residual notes:

- `deploy.yml` runs on every push to `main`. Protect `main` in GitHub (require
  pull-request review and the CI check, disallow force-pushes) so unreviewed
  commits cannot trigger production deploys — the workflow itself does not enforce
  branch protection.
- `ops/postgres/Dockerfile` builds `pg_uuidv7` from source pinned to tag `v1.8.0`
  (not a checksum). Pin/verify a digest if your supply-chain policy requires it.

### Capturing and verifying `SERVER_KNOWN_HOSTS` out-of-band

1. Obtain the server's public host key(s) and fingerprint through a trusted
   channel (provider web/serial console, or a previously trusted SSH session).
   On the server, for example:

   ```sh
   ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub   # SHA256 fingerprint
   cat /etc/ssh/ssh_host_ed25519_key.pub              # "<type> <base64> [comment]"
   ```

2. Build a `known_hosts` line from that public key. Use the bare hostname for
   port 22, or `[host]:port` for any other port:

   ```text
   <SERVER_HOST> ssh-ed25519 AAAA...
   [<SERVER_HOST>]:<SERVER_PORT> ssh-ed25519 AAAA...     # when SERVER_PORT != 22
   ```

   Verify the fingerprint of the line you built (`ssh-keygen -lf`) matches the
   fingerprint printed on the server in step 1. Add additional host key types
   (rsa/ecdsa) only if you want them pinned too; ed25519 is recommended.

3. After the fingerprints match, paste the verified line(s) into the
   `SERVER_KNOWN_HOSTS` secret. Update the secret whenever the server's host keys
   are rotated.

The read replica is enabled on the server side in `.env` (`ENABLE_REPLICA=1`,
`POSTGRES_REPLICA_HOST=postgres-replica`); `scripts/deploy.sh` reads
`ENABLE_REPLICA` from the environment or `.env` and adds `--profile replica`.
No extra workflow secret/variable is required.

## 7. Trigger a deploy

- Push to `main` (e.g. merge a PR), or
- **Actions → Deploy → Run workflow** (`workflow_dispatch`).

`deploy.yml` runs with `concurrency: production` (`cancel-in-progress: false`),
then over SSH as `SERVER_USER`. It deploys the exact commit that triggered the
workflow (`github.sha`), not "whatever is on main":

```sh
cd "$APP_DIR"
# Abort if tracked files were modified locally (untracked .env is fine):
[ -z "$(git status --porcelain --untracked-files=no)" ] || exit 1
git fetch --prune origin main
git cat-file -e "${DEPLOY_SHA}^{commit}" 2>/dev/null || git fetch --depth=1 origin "$DEPLOY_SHA"
git checkout --detach "$DEPLOY_SHA"
chmod +x scripts/deploy.sh
./scripts/deploy.sh
```

Git never discards local changes: a dirty tracked working tree aborts the deploy
with an error (clean it up manually on the server). `.env` is untracked and
ignored, so it is untouched by checkout.

`scripts/deploy.sh` (idempotent):

1. `docker compose pull redis` (best effort); the PostgreSQL and web images are
   built locally from `ops/postgres` and `Dockerfile`.
2. `docker compose up -d --build postgres-primary redis` (plus `--profile replica`
   when `ENABLE_REPLICA=1`).
3. `docker compose run --rm web python manage.py migrate --noinput` — primary
   only (`default`); the replica receives schema through WAL replay.
4. `docker compose up -d --build` for the remaining default services: `web`,
   `worker`, `beat` and `relay` (`caddy` is started separately with its profile).
   The three background services reuse the web image, override the entrypoint so
   they never migrate or rebuild indexes, publish no ports, and wait for `web`
   to be healthy plus Redis to be healthy.
5. `docker compose ps`, then a loopback `/health` probe on `127.0.0.1:${WEB_HOST_PORT}`
   with `X-Forwarded-Proto: https` (expects HTTP 200; prints `web` logs on failure).
6. When `ENABLE_REPLICA=1`, queries
   `SELECT client_addr, state, sync_state FROM pg_stat_replication;` on the
   primary (5 attempts), prints the result, and **warns** (does not fail) if no
   standby is streaming yet.

## 8. Verify

```sh
curl -fsS https://<your.domain>/health          # {"status":"ok"} through Caddy
curl -fsS http://127.0.0.1:8000/health \
  -H 'X-Forwarded-Proto: https'                 # loopback probe on the server
cd /opt/kambhaau-django
docker compose ps                 # web, worker, beat, relay (+ postgres-primary, redis) running
docker compose logs --tail=100 web
docker compose logs --tail=100 worker relay beat
docker compose exec web python manage.py seed_staples --dry-run   # 150 / 10 / 1500
docker compose exec web python manage.py seed_staples             # load pilot data
# Optional background smoke checks:
docker compose exec worker celery -A config inspect ping
docker compose exec relay python manage.py publish_outbox         # one pass; prints claimed/published/retried/failed
```

All `/api/v1/*` responses use the envelope `{"success", "data", "error", "meta"}`
(errors put `{code, message, details}` under `error`); `GET /health` stays plain
`{"status":"ok"}` so the probes above and Docker healthchecks are unaffected.

Real-PostgreSQL integration tests (not run by deploy or CI) cover the
PostgreSQL-only paths and the streaming replica; see the README section
"PostgreSQL integration tests (opt-in, not run by default)" for the env vars and
commands.

## Background processing: worker, beat and relay

The default Compose stack runs three long-lived background services alongside
`web` (all built from the same `Dockerfile` image, non-root `app` user, same
`x-app-env`):

| Service | Entrypoint / command | Role | Healthcheck |
| --- | --- | --- | --- |
| `worker` | `/opt/venv/bin/celery -A config worker -l info -Q ingest,indexing,maintenance --concurrency=${CELERY_WORKER_CONCURRENCY:-2}` | runs `process_ingestion`, `sync_shop_geo`, `purge_ingest_jobs_task`, `purge_outbox_task`, `purge_idempotency_task` | disabled (no HTTP port) |
| `beat` | `/opt/venv/bin/celery -A config beat -l info` | schedules the maintenance tasks (UTC) from `CELERY_BEAT_SCHEDULE` | disabled |
| `relay` | `/opt/venv/bin/python manage.py publish_outbox --loop --interval ${OUTBOX_POLL_INTERVAL_SECONDS:-1} --batch-size ${OUTBOX_BATCH_SIZE:-100}` | claims committed `outbox_events` rows and dispatches Celery tasks; survives transient errors; exits cleanly on SIGTERM/SIGINT | disabled |

- They `depends_on` `web` with `condition: service_healthy` (so migrations and
  index warm-up from `web`'s entrypoint have completed) and `redis` with
  `condition: service_healthy`. No background service publishes a port and all
  use `restart: unless-stopped`.
- `worker`, `beat` and `relay` override the image entrypoint, so they do **not**
  run migrations or rebuild derived read indexes (only `web` does that).
- `web` runs with `CELERY_TASK_ALWAYS_EAGER=false` in Compose; local non-Docker
  development defaults to eager and needs no broker/worker.

| Knob | Compose/default | Purpose |
| --- | --- | --- |
| `CELERY_BROKER_URL` | `redis://redis:6379/1` | broker URL; Redis DB 1 is separate from the optional GEO index DB 0 |
| `CELERY_RESULT_BACKEND` | empty → `None` | results are ignored (`CELERY_TASK_IGNORE_RESULT=True`) |
| `CELERY_TASK_ALWAYS_EAGER` | `false` (Compose default; forced `false` by `config.settings.production` ignoring env), `true` in local/test | local/test inline dispatch via the eager relay |
| `CELERY_WORKER_CONCURRENCY` | `2` | worker child processes (`--concurrency`) |
| `OUTBOX_MAX_ATTEMPTS` | `5` | dispatch failures before dead-letter (`failed_at`) |
| `OUTBOX_CLAIM_TIMEOUT_SECONDS` | `60` | relay claim lease; expiry lets another relay reclaim after a crash |
| `OUTBOX_POLL_INTERVAL_SECONDS` | `1` | `publish_outbox --loop` poll interval |
| `OUTBOX_BATCH_SIZE` | `100` | max rows claimed per relay pass |
| `OUTBOX_MAX_BACKOFF_SECONDS` | `3600` | cap for `2^attempts` retry backoff |
| `OUTBOX_RETENTION_DAYS` | `7` | delete published rows whose `published_at` is older than this |
| `OUTBOX_FAILED_RETENTION_DAYS` | `30` | delete dead-lettered rows whose `failed_at` is older than this |
| `INGEST_STUCK_MINUTES` | `15` | `processing` ingestion jobs older than this are failed by retention |
| `IDEMPOTENCY_TTL_HOURS` | `24` | replay window / `expires_at` for `Idempotency-Key` records |
| `IDEMPOTENCY_LOCK_TIMEOUT_SECONDS` | `60` | fresh in-progress lease window before stale takeover |

### Swapping to RabbitMQ (no code changes)

Redis is the shipped default broker because Compose already runs Redis. To use
RabbitMQ instead:

1. Provision RabbitMQ (managed service or your own broker container; Compose
   does not ship a `rabbitmq` service). Create a vhost/user with permissions
   for the queues `ingest`, `indexing`, `maintenance`.
2. Set in `.env`:
   `CELERY_BROKER_URL=amqp://<user>:<password>@<rabbitmq-host>:5672//`
   (the double slash is the default vhost; use `/vhost` for a named vhost).
   Leave `CELERY_RESULT_BACKEND` empty (results are ignored).
3. Redeploy/restart `web`, `worker`, `beat` and `relay` so all processes read
   the same broker URL (`docker compose up -d --force-recreate web worker beat relay`
   or the normal deploy). The Redis-only `visibility_timeout` transport option is
   automatically omitted for AMQP URLs; RabbitMQ uses native per-message acks.
4. Redis can remain for the optional Redis GEO read index (`GEO_BACKEND=redis`);
   Compose `web`/background services still `depends_on` Redis health, so leave
   the `redis` service running (or edit Compose if you remove the GEO option
   entirely). Stop/redirect the old Redis DB 1 only after the queues are drained.

`CELERY_BROKER_URL` accepts any Kombu/Celery broker URL, so no application code
changes are needed. DLQ/retry semantics are owned by the outbox (`failed_at`,
`attempts`, `available_at`), not broker-specific features.

### Scheduled retention (Celery beat)

The beat schedule runs in UTC (`CELERY_TIMEZONE="UTC"`); the management commands
remain runnable manually.

| Beat entry | Schedule | Task | What it does |
| --- | --- | --- | --- |
| `purge-ingest-jobs-daily` | daily 03:00 | `services.tasks.purge_ingest_jobs_task` | marks `pending` jobs older than 14 days failed; marks `processing` jobs older than `INGEST_STUCK_MINUTES` (15) failed; deletes failed/completed jobs older than 14 days (`created_at`) and `needs_review` jobs older than 30 days; committed prices/history stay in `shop_prices`/`price_history` |
| `purge-outbox-daily` | daily 03:15 | `services.tasks.purge_outbox_task` | deletes published outbox rows whose `published_at` is older than `OUTBOX_RETENTION_DAYS` (7) and dead-lettered rows whose `failed_at` is older than `OUTBOX_FAILED_RETENTION_DAYS` (30); pending/retrying rows are never deleted |
| `purge-idempotency-hourly` | hourly at :30 | `services.tasks.purge_idempotency_task` | deletes `idempotency_records` past `expires_at` |

Manual fallback (idempotent; an immediate re-run reports zeros):

```sh
docker compose exec -T web python manage.py purge_ingest_jobs --older-than-days 14 --needs-review-days 30
# optional override of the stuck-processing window:
docker compose exec -T web python manage.py purge_ingest_jobs --stuck-minutes 15
```

No host cron entry is required while `beat` and `worker` are running; if you
disable them, schedule the commands from cron/systemd instead.

### Idempotency-Key operations

`POST /api/v1/prices/manual`, `POST /api/v1/shops` and
`POST /api/v1/ingest/jobs/{id}/confirm` accept an optional `Idempotency-Key`
(1–255 chars `[A-Za-z0-9._:-]`) and replay a completed 2xx response with
`Idempotency-Replayed: true`; a different request under the same key returns
`409 idempotency_conflict`, a fresh in-flight lease returns
`409 idempotency_in_progress`. Rows live in `idempotency_records` on the primary
and are purged hourly by beat after `IDEMPOTENCY_TTL_HOURS` (24). `GET`/search/
nearby/basket and multipart uploads are not wrapped. No payments/orders/stock
features exist; the mechanism is the reusable retry-safety primitive for future
important transactions.

### Background processing troubleshooting

| Symptom | Likely cause / fix |
| --- | --- |
| `worker`/`beat`/`relay` not running or restarting | `docker compose ps`; `docker compose logs --tail=100 worker beat relay`; they wait for `web` healthy (check `web` migration/health logs) and `redis` healthy; missing required env (`DJANGO_SECRET_KEY`, `ADMIN_TOKEN`, `POSTGRES_PASSWORD`) fails production settings fast |
| Uploads/registrations stay `pending` in Compose (`CELERY_TASK_ALWAYS_EAGER=false`) | inspect relay logs; `docker compose exec relay python manage.py publish_outbox` runs one pass and prints counts; check `outbox_events` backlog (query below) and broker connectivity (`docker compose exec worker celery -A config inspect ping`) |
| Broker down / connection errors | relay logs `outbox.dispatch_failed ... error=OperationalError/ConnectionError`; rows stay pending and retry with `2^attempts` backoff up to `OUTBOX_MAX_ATTEMPTS` then get `failed_at`; fix Redis/RabbitMQ, then rows with `failed_at` need manual re-enqueue or replay (dead-lettered rows are retained 30 days). `worker` logs connection errors until broker recovers |
| Outbox backlog query | `docker compose exec postgres-primary sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT event_type, count(*) , min(created_at), min(available_at) FROM outbox_events WHERE published_at IS NULL AND failed_at IS NULL GROUP BY event_type;"'` |
| Failed (dead-lettered) outbox rows | `... -c "SELECT id, event_type, aggregate_id, attempts, failed_at, left(last_error, 200) AS error FROM outbox_events WHERE failed_at IS NOT NULL ORDER BY failed_at DESC LIMIT 20;"` — fix the cause, then re-enqueue via a new event/row (or clear `failed_at`/`attempts`/`claimed_at` deliberately) |
| Stuck ingestion jobs | workers re-run `processing` jobs on redelivery; if a job stays `processing`, `docker compose exec worker celery -A config inspect active` / `reserved`; retention marks `processing` jobs older than `INGEST_STUCK_MINUTES` failed on the next `purge_ingest_jobs_task`, and `docker compose exec web python manage.py purge_ingest_jobs` runs it now. Non-terminal `pending` jobs waiting on outbox show in the outbox backlog query |
| Celery ping fails / no workers respond | `docker compose exec worker celery -A config inspect ping`; verify `CELERY_BROKER_URL` matches on `worker`, `beat`, `relay`, `web`; verify worker queue list includes `ingest,indexing,maintenance`; `docker compose logs worker` |
| Idempotent retry returns 409 `idempotency_conflict` | same `Idempotency-Key` was sent with a different path/body; use a new key for a genuinely different request or fix the client payload |
| Idempotent retry returns 409 `idempotency_in_progress` | another request with the same key is still inside the lock window (`IDEMPOTENCY_LOCK_TIMEOUT_SECONDS`, 60 s); wait/retry, or after timeout the same request takes over the stale lease. Inspect `idempotency_records` rows for `scope,key,status,updated_at` if needed; expired rows are purged hourly |
| Migrations after upgrade | `web` entrypoint runs `migrate`; new migrations are additive (`catalog/0003` adds nullable `pending_input_json`; `outbox/0001` and `idempotency/0001` create tables). Verify with `docker compose exec web python manage.py showmigrations outbox idempotency catalog` |


## 9. Rollback

- Application rollback (preferred for this repo's workflow): revert the bad
  commit on `main` (`git revert <sha>` and push). The resulting workflow deploys
  the new revert commit's exact SHA through the normal path.
- Emergency server-side rollback (detached checkout of a known-good SHA):

  ```sh
  cd /opt/kambhaau-django
  git status --porcelain --untracked-files=no   # must be empty
  git fetch origin
  git checkout --detach <previous-good-sha>
  ./scripts/deploy.sh
  ```

  The next push/manual workflow run will check out that run's `github.sha`
  instead (detached HEAD is expected and not an error).
- Database: migrations are forward-only in production. `0002_postgres_objects`
  has a vendor-guarded reverse, but reversing a migration that dropped/rewrote
  data is risky — prefer a forward fix migration. The outbox/Celery/idempotency
  migrations are additive (`catalog/0003_ingestionjob_pending_input_json`,
  `outbox/0001_initial`, `idempotency/0001_initial`); rolling back the app code
  leaves those nullable/new tables harmless (old code ignores them), and the
  unknown migration rows are simply unused. Back up with `pg_dump` before risky
  releases as below. Take a `pg_dump` backup before
  risky releases:

  ```sh
  docker compose exec -T postgres-primary sh -c \
    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > backup-$(date +%F).dump
  ```

## Read replica operations

### Bring-up (demo, same server)

The replication role and `pg_hba.conf` entry are created **only on a fresh
primary data directory** by `ops/postgres/init/002-primary-replication.sh`, which
needs `POSTGRES_REPLICATION_PASSWORD` (bootstrap-generated).

```sh
cd /opt/kambhaau-django

# Fresh primary + standby
docker compose --profile replica up -d --build postgres-primary redis postgres-replica

# Verify streaming from the primary:
docker compose exec postgres-primary sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT client_addr, state, sync_state FROM pg_stat_replication;"'

# Verify the standby is in recovery and measure lag:
docker compose exec postgres-replica sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT status, sender_host, last_msg_receipt_time FROM pg_stat_wal_receiver;" -c "SELECT now() - pg_last_xact_replay_timestamp() AS replay_lag, pg_is_in_recovery();"'

# Enable app reads from the standby in .env, then redeploy:
#   ENABLE_REPLICA=1
#   POSTGRES_REPLICA_HOST=postgres-replica
./scripts/deploy.sh
```

On startup `ops/postgres/replica-entrypoint.sh` waits for the primary, writes a
0600 `PGPASSFILE`, runs `pg_basebackup -h postgres-primary -U replicator -D $PGDATA
-Fp -Xs -P -R` only when `$PGDATA/PG_VERSION` is absent, and then starts
PostgreSQL (`hot_standby=on`). Restarts reuse the existing data directory.

Replication is **asynchronous** (no `synchronous_standby_names` on the primary),
so writes never wait on the standby and discovery reads may lag briefly. To make
commits wait for standby acknowledgement set `synchronous_standby_names = '*'`
(or a named standby) and `synchronous_commit = 'on'`/`'remote_apply'` on the
primary — at the cost of writes blocking/failing when the synchronous standby is
disconnected. No physical replication slot is created, so a long standby outage
can recycle the WAL the standby still needs; in that case remove the replica
volume and start it again for a fresh base backup (see troubleshooting).

**Existing primary volume without the replication role?** Init scripts do not
re-run. Run once as the superuser and reload:

```sh
docker compose exec postgres-primary sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<SQL
CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '"'"'<POSTGRES_REPLICATION_PASSWORD>'"'"';
SQL'
# append once to pg_hba.conf then reload:
#   host replication replicator all scram-sha-256
docker compose exec postgres-primary psql -U "$POSTGRES_USER" -c "SELECT pg_reload_conf();"
```

Then start `postgres-replica` (it creates the standby from scratch). If a
previous half-initialised replica volume exists, remove it first:
`docker compose --profile replica rm -sf postgres-replica && docker volume rm kambhaau-django_postgres_replica_data`
(adjust the project name prefix from `docker volume ls`).

### Production (separate / managed standby)

With both `POSTGRES_HOST` and `POSTGRES_REPLICA_HOST` pointing at real endpoints:
- primary: run migrations and all writes; ensure the replication role/pg_hba (or
  provider setting) allows the standby to stream;
- replica: a provider-managed read replica / standby endpoint reachable with the
  `POSTGRES_REPLICA_*` credentials;
- no code changes: `config.settings.production` adds the alias and router when
  `POSTGRES_REPLICA_HOST` is set, and `scripts/deploy.sh`'s local `postgres-replica`
  profile is only needed for the Compose demo (do not set `ENABLE_REPLICA=1` if
  using a managed standby).

### Manual promotion (if the primary is lost)

1. Stop writers: `docker compose stop web` (and `caddy` if used).
2. Promote the standby:

   ```sh
   docker compose exec postgres-replica sh -c \
     'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT pg_promote();"'
   # confirm: SELECT pg_is_in_recovery();  -- should be false
   ```

   (`pg_ctl promote -D "$PGDATA"` inside the container is equivalent.)
3. Repoint env: set `POSTGRES_HOST=postgres-replica`, `POSTGRES_REPLICA_HOST=`
   (and either drop `ENABLE_REPLICA` or start building a new standby), then
   `./scripts/deploy.sh`.
4. Rebuild the old primary as the new replica **carefully**: do not simply start
   it — it may have diverged. The safe path is to discard its data volume and
   run `pg_basebackup` from the new primary (the replica entrypoint does this on
   an empty `PGDATA`). Using `pg_rewind` is possible but only when the old
   primary was shut down cleanly and you understand the WAL timeline; when in
   doubt, rebuild from base backup. Any transactions not replicated before the
   failure are lost.

### Rollback note

Rolling back the app after enabling replica reads is just redeploying the
previous commit; the router keeps working. To go back to a single database
immediately, remove `POSTGRES_REPLICA_HOST` from `.env` (and `ENABLE_REPLICA=1`)
and redeploy — the app stops routing reads to the standby.

### Replica troubleshooting

| Symptom | Likely cause / fix |
| --- | --- |
| `WARNING: no streaming replica reported` after deploy | replica still booting or `pg_basebackup` failed: `docker compose --profile replica logs postgres-replica`; confirm env has `ENABLE_REPLICA=1` and app env has `POSTGRES_REPLICA_HOST=postgres-replica` |
| `pg_basebackup: error: connection to server ... FATAL: password authentication failed` | `POSTGRES_REPLICATION_PASSWORD` in the server `.env` differs from the role created on the primary (init script only runs on fresh volumes) or `pg_hba.conf` lacks the `host replication` line |
| `replication slot` / disk growth | this setup creates **no** replication slots (standby streams without one). If you add slots, monitor `pg_replication_slots` and set `max_slot_wal_keep_size`; a dead slot can pin WAL and fill the disk |
| Standby stuck, "requested WAL segment ... has already been removed" | replica was offline too long and WAL was recycled (no replication slot retains it); stop it, remove `postgres_replica_data` volume, start it again to re-run `pg_basebackup` |
| Replication lag on discovery reads | expected with asynchronous replication (no `synchronous_standby_names`); check `pg_stat_replication.replay_lag` / `now() - pg_last_xact_replay_timestamp()` on the standby. Read-after-write callers can use `.using("default")`; enabling synchronous replication trades write latency/availability for zero lag |
| Replica connects as wrong user / database missing | base backup copies roles and databases from the primary; the `POSTGRES_REPLICA_USER`/`PASSWORD` are only for app reads on the promoted/new primary — keep the primary's `POSTGRES_USER` password in sync |

## Automated releases (`release.yml`)

`release.yml` runs python-semantic-release v9 (the Python-native `release-it`
analogue; config in `pyproject.toml` under `[tool.semantic_release]`) on push to
`main` and on **Actions → Release → Run workflow**:

1. Checkout full history/tags (`actions/checkout@v4`, `fetch-depth: 0`) using
   `permissions: contents: write` and `GH_TOKEN=${{ secrets.GITHUB_TOKEN }}`.
2. Skip when HEAD already starts with `chore(release):` (self-trigger loop
   guard; `GITHUB_TOKEN` events also do not re-trigger workflows).
3. Install `requirements-dev.txt` with uv and run
   `semantic-release version && semantic-release publish`. `version` computes
   the next semver from Conventional Commits on `main`, bumps
   `pyproject.toml:project.version`, regenerates `CHANGELOG.md` (full-history
   `init` mode), commits `chore(release): vX.Y.Z`, creates/pushes tag `vX.Y.Z`,
   and creates the GitHub Release with generated notes. `publish` uploads
   nothing (`dist_glob_patterns = []`; no distribution artifacts are built).

Version rules: `fix`/`perf` → patch, `feat` → minor, `feat!`/`fix!`/`BREAKING
CHANGE:` → major at ≥ 1.0 but **minor while 0.x** (`major_on_zero = false`,
`allow_zero_version = true`); other Conventional types (`chore`, `docs`, `ci`,
`test`, `refactor`, `build`, `style`) do not release. The first run releases
`v0.1.0` (no previous tag); `CHANGELOG.md` is generated by that run and is not
committed beforehand.

Triggering: merge to `main` or run the **Release** workflow manually.

- **Branch protection:** the workflow pushes the release commit and tag
  directly to `main` with `GITHUB_TOKEN`. If `main` is protected, allow the
  Actions bot to bypass the rules (or use a suitable token/app), or adopt a
  PR-based release flow (out of scope here). The release commit author in CI is
  `github-actions[bot]`.
- **Permissions:** repository workflow permissions must allow `contents: write`
  (set in the workflow; if your org restricts default permissions, ensure the
  workflow-level `permissions` block is honoured).
- **Local dry run** (without touching git or GitHub):

  ```sh
  .venv/bin/semantic-release version --print       # next version
  .venv/bin/semantic-release version --print-tag   # next tag, e.g. v0.1.0
  .venv/bin/semantic-release --noop -v version     # preview changelog/release notes
  ```

  PSR resolves the git remote `origin` at config load, so run this from a clone
  that has an `origin` remote; `GH_TOKEN` is only required for real pushes/API.

## 10. Troubleshooting (deploy pipeline)

| Symptom | Cause / fix |
| --- | --- |
| `Host key verification failed` | `SERVER_KNOWN_HOSTS` is missing/stale or formatted for the wrong port (non-22 entries need `[host]:port`). Re-capture the host key out-of-band (see "Capturing and verifying `SERVER_KNOWN_HOSTS`") and update the secret. There is no deploy-time host-key fetch fallback. |
| `ERROR: tracked local modifications in ...` from deploy | someone edited tracked files in `APP_DIR` on the server; inspect `git status --short --untracked-files=no` and discard/commit manually. `.env` and other untracked files do not block deploys. |
| `Permission denied (publickey)` | `SERVER_SSH_KEY` does not match a key in `~<SERVER_USER>/.ssh/authorized_keys`; check `SERVER_USER`, key type, and that the private key includes its header/footer |
| `permission denied while trying to connect to the Docker daemon socket` | user not in `docker` group or session not refreshed after `usermod`: re-login over SSH (or run deploy as root) |
| `ERROR: missing .env` from `deploy.sh` | run bootstrap or create `.env` from `.env.production.example` on the server |
| `DJANGO_SECRET_KEY ... placeholders are rejected` in `web` logs | `.env` still has `CHANGE-ME` values; fill real secrets (bootstrap generates them) |
| Port already allocated | change `WEB_HOST_PORT`, `POSTGRES_HOST_PORT`, `REDIS_HOST_PORT`, `POSTGRES_REPLICA_HOST_PORT` in `.env`; Caddy needs host 80/443 free |
| `docker compose --profile replica config` vs runtime mismatch | profile not active: `ENABLE_REPLICA=1` was not set or `docker compose` was run without `--profile replica` |
| Health probe fails after deploy | `docker compose logs --tail=100 web`; common causes: DB not healthy, migration error, `DJANGO_ALLOWED_HOSTS` missing the host, `SECURE_SSL_REDIRECT=true` without the proxy header |
| GitHub Actions skips public health check | `vars.APP_URL` is unset (expected notice); set the repository/environment variable to enable the final curl |
