"""Integration-test settings: real PostgreSQL (and optional streaming replica).

Not used by default; pytest runs with ``config.settings.test`` (SQLite). Run the
``integration``-marked tests against the Compose PostgreSQL stack with::

    POSTGRES_HOST=localhost \\
    DJANGO_SETTINGS_MODULE=config.settings.integration \\
    .venv/bin/python -m pytest -m integration

``POSTGRES_HOST`` (or ``INTEGRATION_DB=1``) gates the tests; this module wires
Django to the real PostgreSQL primary using the same ``POSTGRES_*`` env vars as
the app, adds the ``replica`` alias and ``PrimaryReplicaRouter`` when
``POSTGRES_REPLICA_HOST`` is set (same wiring as production), and disables the
psycopg pool so pytest-django test-database handling stays simple.
"""

from __future__ import annotations

from .base import *  # noqa: F401,F403

DEBUG = False
SECRET_KEY = "integration-test-secret-key-not-for-production-0123456789"
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]
ALLOW_INSECURE_DEV = True

# Tests never touch external services; pin every runtime knob.
GEO_BACKEND = "postgres"
SEARCH_BACKEND = "postgres"
SEARCH_CACHE_TTL_SECONDS = 0.0
ROUTING_PROVIDER = "haversine"
ADMIN_TOKEN = "integration-admin-token-0123456789abcdef"
MAX_UPLOAD_BYTES = 10_000_000
ALLOWED_AUDIO_TYPES = frozenset(
    {"audio/webm", "audio/mp4", "audio/ogg", "audio/mpeg", "audio/wav"}
)
ALLOWED_IMAGE_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/heic"}
)
CORS_ALLOWED_ORIGINS = ["http://localhost:5173"]

# Integration tests exercise the same inline/eager path as unit tests (no broker).
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = None
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_BROKER_TRANSPORT_OPTIONS = {}
OUTBOX_MAX_ATTEMPTS = 5
OUTBOX_CLAIM_TIMEOUT_SECONDS = 60
OUTBOX_POLL_INTERVAL_SECONDS = 1.0
OUTBOX_BATCH_SIZE = 100
OUTBOX_MAX_BACKOFF_SECONDS = 3600
OUTBOX_RETENTION_DAYS = 7
OUTBOX_FAILED_RETENTION_DAYS = 30
INGEST_STUCK_MINUTES = 15
IDEMPOTENCY_TTL_HOURS = 24
IDEMPOTENCY_LOCK_TIMEOUT_SECONDS = 60

# Same gating as production: replica alias/router only when configured.
DATABASE_ROUTERS = (
    ["config.routers.PrimaryReplicaRouter"] if "replica" in DATABASES else []
)

# No psycopg pool in tests (short-lived sessions; keeps test DB switching simple).
for _db_config in DATABASES.values():
    if "OPTIONS" in _db_config:
        _db_config["OPTIONS"] = {
            key: value
            for key, value in _db_config["OPTIONS"].items()
            if key != "pool"
        }
