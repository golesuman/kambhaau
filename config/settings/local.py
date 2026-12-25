"""Local development settings (the ``manage.py`` default).

Dev-only conveniences are explicit opt-ins: ``ALLOW_INSECURE_DEV=true`` (JSON
fake uploads, tokenless admin writes when ``ADMIN_TOKEN`` is unset, dev
``SECRET_KEY`` fallback) must be set deliberately. Never used by
``config.wsgi``/``config.asgi`` or the container image.
"""

from __future__ import annotations

from .base import *  # noqa: F401,F403
from .base import env_bool, env_csv

DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = list(env_csv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1"))

# Local development defaults to the eager relay: after each write transaction
# the outbox is published inline, so runserver needs no Redis or Celery worker.
# Export CELERY_TASK_ALWAYS_EAGER=false to enqueue to a real broker instead.
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_TASK_ALWAYS_EAGER", True)
# Surface unexpected inline task failures (matching test.py) instead of letting
# Celery's eager tracer swallow them; the outbox relay records a retry instead
# of marking the event published.
CELERY_TASK_EAGER_PROPAGATES = env_bool("CELERY_TASK_EAGER_PROPAGATES", True)

# Fail closed like production: insecure development behaviour is opt-in only.
ALLOW_INSECURE_DEV = env_bool("ALLOW_INSECURE_DEV", False)

if not SECRET_KEY:
    if ALLOW_INSECURE_DEV:
        SECRET_KEY = "dev-only-insecure-key-change-me-local"
    else:
        raise RuntimeError(
            "DJANGO_SECRET_KEY must be set for local development, or opt in to "
            "insecure dev mode with ALLOW_INSECURE_DEV=true"
        )

# Local development is always single-database: drop any replica alias that
# base.py would build from POSTGRES_REPLICA_HOST, and never install the router.
DATABASES = {"default": DATABASES["default"]}
DATABASE_ROUTERS = []

# Local SQLite is opt-in: `DJANGO_DB_ENGINE=django.db.backends.sqlite3` is
# already handled in base.py; the default stays PostgreSQL on localhost.
