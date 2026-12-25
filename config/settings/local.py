"""Local development settings (the ``manage.py`` default).

These are dev-only defaults, never used by ``config.wsgi``/``config.asgi`` or the
container image (both default to ``config.settings.production``).
"""

from __future__ import annotations

from .base import *  # noqa: F401,F403
from .base import env_bool, env_csv

DEBUG = env_bool("DJANGO_DEBUG", True)
ALLOWED_HOSTS = list(env_csv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1"))

# Local development defaults to the documented dev escape hatch (JSON fake
# uploads, tokenless admin writes when ADMIN_TOKEN is unset). Set
# ALLOW_INSECURE_DEV=false to exercise the production gates locally.
ALLOW_INSECURE_DEV = env_bool("ALLOW_INSECURE_DEV", True)

if not SECRET_KEY:
    if ALLOW_INSECURE_DEV:
        SECRET_KEY = "dev-only-insecure-key-change-me-local"
    else:
        raise RuntimeError(
            "DJANGO_SECRET_KEY must be set when ALLOW_INSECURE_DEV is false "
            "(or set ALLOW_INSECURE_DEV=true for local development)"
        )

# Local development is always single-database: drop any replica alias that
# base.py would build from POSTGRES_REPLICA_HOST, and never install the router.
DATABASES = {"default": DATABASES["default"]}
DATABASE_ROUTERS = []

# Local SQLite is opt-in: `DJANGO_DB_ENGINE=django.db.backends.sqlite3` is
# already handled in base.py; the default stays PostgreSQL on localhost.
