"""Test settings: deterministic, fast, no external services.

SQLite in-memory replaces PostgreSQL (the Postgres-only migration 0002 is a
vendor-guarded no-op there), and the autocomplete cache TTL is 0 so tests never
depend on a previous request's cache entry. Cache tests enable it explicitly
with ``override_settings(SEARCH_CACHE_TTL_SECONDS=15)``.
"""

from __future__ import annotations

from .base import *  # noqa: F401,F403

DEBUG = False
SECRET_KEY = "test-secret-key-not-for-production-use-only"
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]
ALLOW_INSECURE_DEV = True

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": ":memory:",
    }
}
DATABASE_ROUTERS = []  # tests are always single-database

# Pin every runtime knob so a developer's shell environment cannot change a test.
GEO_BACKEND = "postgres"
SEARCH_BACKEND = "postgres"
SEARCH_CACHE_TTL_SECONDS = 0.0
ROUTING_PROVIDER = "haversine"
ADMIN_TOKEN = ""
STALENESS_DAYS = 14
DEFAULT_RADIUS_KM = 3.0
MAX_UPLOAD_BYTES = 10_000_000
MAX_REQUEST_BODY_BYTES = MAX_UPLOAD_BYTES + 65_536
ALLOWED_AUDIO_TYPES = frozenset(
    {"audio/webm", "audio/mp4", "audio/ogg", "audio/mpeg", "audio/wav"}
)
ALLOWED_IMAGE_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/webp", "image/heic"}
)
CORS_ALLOWED_ORIGINS = ["http://localhost:5173"]

# Background work runs eagerly in tests: the post-transaction eager relay
# executes tasks inline (no broker, Redis or worker) and task exceptions surface.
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

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
}
