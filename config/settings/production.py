"""Production settings: fail fast on missing or unsafe configuration.

No dev fallbacks exist here. ``DJANGO_SECRET_KEY``, ``ADMIN_TOKEN`` and
``DJANGO_ALLOWED_HOSTS`` must be supplied explicitly, demo/placeholder values
are rejected, and the insecure-dev escape hatch is always off.
"""

from __future__ import annotations

from .base import *  # noqa: F401,F403
from .base import env_bool, env_csv, env_int

# Case-insensitive markers of demo/example values; CI dummy secrets and real
# generated secrets (openssl rand -hex) do not contain any of these.
_PLACEHOLDER_MARKERS = (
    "change-me",
    "changeme",
    "dev-only",
    "example",
    "placeholder",
    "insecure",
    "todo",
)


def _looks_like_placeholder(value: str) -> bool:
    lowered = value.casefold()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


DEBUG = False
ALLOW_INSECURE_DEV = False
# Production always runs the relay + Celery workers; never dispatch inline,
# regardless of CELERY_TASK_ALWAYS_EAGER in the environment.
CELERY_TASK_ALWAYS_EAGER = False

if (
    not SECRET_KEY
    or len(SECRET_KEY) < 32
    or _looks_like_placeholder(SECRET_KEY)
):
    raise RuntimeError(
        "DJANGO_SECRET_KEY must be a real value of at least 32 characters "
        "(e.g. `openssl rand -hex 32`); demo/placeholder values are rejected"
    )

if (
    not ADMIN_TOKEN
    or len(ADMIN_TOKEN) < 16
    or _looks_like_placeholder(ADMIN_TOKEN)
):
    raise RuntimeError(
        "ADMIN_TOKEN must be a real value of at least 16 characters "
        "(e.g. `openssl rand -hex 24`); demo/placeholder values are rejected"
    )

ALLOWED_HOSTS = list(env_csv("DJANGO_ALLOWED_HOSTS", ""))
if not ALLOWED_HOSTS:
    raise RuntimeError("DJANGO_ALLOWED_HOSTS must list the public hostname(s)")
if "*" in ALLOWED_HOSTS:
    raise RuntimeError("DJANGO_ALLOWED_HOSTS must not contain '*'")

# Caddy terminates TLS and forwards X-Forwarded-Proto; direct HTTP requests are
# redirected to HTTPS unless SECURE_SSL_REDIRECT=false is set explicitly.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", True)
SECURE_HSTS_SECONDS = env_int("SECURE_HSTS_SECONDS", 31536000)
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("SECURE_HSTS_INCLUDE_SUBDOMAINS", True)
SECURE_HSTS_PRELOAD = env_bool("SECURE_HSTS_PRELOAD", True)
SESSION_COOKIE_SECURE = env_bool("SESSION_COOKIE_SECURE", True)
CSRF_COOKIE_SECURE = env_bool("CSRF_COOKIE_SECURE", True)
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
X_FRAME_OPTIONS = "DENY"

# Read replica: only when POSTGRES_REPLICA_HOST built a "replica" alias. The
# router sends catalog discovery reads there and keeps every write on primary;
# the custom QuerySets call execute_or_fallback()/fall back to primary if a
# replica read fails. Without POSTGRES_REPLICA_HOST this is single-database.
DATABASE_ROUTERS = (
    ["config.routers.PrimaryReplicaRouter"] if "replica" in DATABASES else []
)
