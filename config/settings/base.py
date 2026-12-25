"""Settings shared by every environment.

Every runtime knob is an environment variable (see ``.env.example``). Nothing in
this file weakens security on its own: environment modules decide DEBUG, keys,
database, and whether the opt-in ``ALLOW_INSECURE_DEV`` escape hatch is on.
Locked domain constants live with their code: travel rates in
``services/optimizer.py`` and matching constants in ``services/matcher.py``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent.parent


def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_csv(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(item.strip() for item in os.getenv(name, default).split(",") if item.strip())


def env_float(name: str, default: float) -> float:
    return float(os.getenv(name, str(default)))


def env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


# --- Core -------------------------------------------------------------------
# Never a usable default here: local.py and production.py decide how a missing
# SECRET_KEY is handled, and test.py pins a fixed non-production key.
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "")
DEBUG = False
ALLOWED_HOSTS: list[str] = []

# Local/dev escape hatch: accepts JSON fake uploads and skips the admin token
# when ADMIN_TOKEN is unset. production.py forces this off regardless of env.
ALLOW_INSECURE_DEV = env_bool("ALLOW_INSECURE_DEV", False)

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "corsheaders",
    "rest_framework",
    "catalog",
    "api",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Rejects over-sized bodies from Content-Length before any parser/uploads run.
    "api.middleware.PayloadTooLargeMiddleware",
    "django.middleware.common.CommonMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Database ---------------------------------------------------------------
# PostgreSQL 16 (PostGIS + pg_trgm + pgvector + pg_uuidv7) is the production
# database. Tests override DATABASES with in-memory SQLite; a local developer
# may opt into SQLite with DJANGO_DB_ENGINE=django.db.backends.sqlite3.
#
# A read replica alias is added only when POSTGRES_REPLICA_HOST is set. The
# same code works for a colocated container (compose profile "replica") or a
# separate/managed standby: only the env endpoints differ.
REPLICA_READ_MODELS = [
    "catalog.CanonicalProduct",
    "catalog.Shop",
    "catalog.ShopPrice",
    "catalog.PriceHistory",
]
DATABASE_ROUTERS: list[str] = []


def _env_flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    return environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _pool_options(
    environ: Mapping[str, str], size_name: str, overflow_name: str
) -> dict[str, object]:
    pool_size = int(environ.get(size_name, "5"))
    return {
        "min_size": pool_size,
        "max_size": pool_size + int(environ.get(overflow_name, "5")),
        "timeout": float(environ.get("DB_POOL_TIMEOUT_SECONDS", "30.0")),
    }


def build_databases(environ: Mapping[str, str] | None = None) -> dict[str, dict]:
    """Build the DATABASES mapping from an environment (defaults to os.environ)."""
    env = os.environ if environ is None else environ
    engine = env.get("DJANGO_DB_ENGINE", "django.db.backends.postgresql")

    if engine.endswith("sqlite3"):
        return {
            "default": {
                "ENGINE": engine,
                "NAME": env.get("DJANGO_SQLITE_PATH", str(BASE_DIR / "db.sqlite3")),
                "OPTIONS": {},
            }
        }

    options: dict[str, object] = {"options": "-c pg_trgm.similarity_threshold=0.25"}
    pool_enabled = _env_flag(env, "DB_POOL_ENABLED", True)
    if pool_enabled:
        options["pool"] = _pool_options(env, "DB_POOL_SIZE", "DB_MAX_OVERFLOW")

    # Django's psycopg pool rejects persistent connections (CONN_MAX_AGE > 0).
    # The pool itself keeps connections alive, so CONN_MAX_AGE is forced to 0
    # when pooling is enabled; without pooling the env value is honoured.
    conn_max_age = 0 if pool_enabled else int(env.get("CONN_MAX_AGE", "60"))
    databases: dict[str, dict] = {
        "default": {
            "ENGINE": engine,
            "NAME": env.get("POSTGRES_DB", "kambhaau"),
            "USER": env.get("POSTGRES_USER", "kambhaau"),
            "PASSWORD": env.get("POSTGRES_PASSWORD", "kambhaau"),
            "HOST": env.get("POSTGRES_HOST", "localhost"),
            "PORT": env.get("POSTGRES_PORT", "5432"),
            "CONN_MAX_AGE": conn_max_age,
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": options,
        }
    }

    replica_host = env.get("POSTGRES_REPLICA_HOST", "").strip()
    if replica_host:
        replica_options: dict[str, object] = {
            "options": options["options"],
        }
        if "pool" in options:
            replica_options["pool"] = _pool_options(
                env, "DB_REPLICA_POOL_SIZE", "DB_REPLICA_MAX_OVERFLOW"
            )
        databases["replica"] = {
            "ENGINE": engine,
            "NAME": env.get("POSTGRES_REPLICA_DB") or env.get("POSTGRES_DB", "kambhaau"),
            "USER": env.get("POSTGRES_REPLICA_USER") or env.get("POSTGRES_USER", "kambhaau"),
            "PASSWORD": env.get("POSTGRES_REPLICA_PASSWORD")
            or env.get("POSTGRES_PASSWORD", "kambhaau"),
            "HOST": replica_host,
            "PORT": env.get("POSTGRES_REPLICA_PORT", "5432"),
            "CONN_MAX_AGE": conn_max_age,
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": replica_options,
        }
    return databases


DATABASES = build_databases()

# --- DRF --------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.MultiPartParser",
        "rest_framework.parsers.FormParser",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
    "EXCEPTION_HANDLER": "api.exceptions.error_envelope_handler",
    "UNAUTHENTICATED_USER": None,
}

# --- CORS -------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = list(
    env_csv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
)
CORS_ALLOW_METHODS = ["GET", "POST", "OPTIONS"]
CORS_ALLOW_HEADERS = ["content-type", "x-admin-token"]
CORS_ALLOW_CREDENTIALS = False

# --- KamBhaau runtime configuration -----------------------------------------
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
GEO_BACKEND = os.getenv("GEO_BACKEND", "postgres")
SEARCH_BACKEND = os.getenv("SEARCH_BACKEND", "postgres")
SEARCH_CACHE_TTL_SECONDS = env_float("SEARCH_CACHE_TTL_SECONDS", 15.0)
REDIS_GEO_KEY = os.getenv("REDIS_GEO_KEY", "kambhaau:shops:geo")
REDIS_GEO_TIMEOUT_SECONDS = env_float("REDIS_GEO_TIMEOUT_SECONDS", 0.2)
MEILI_URL = os.getenv("MEILI_URL", "http://meilisearch:7700")
MEILI_MASTER_KEY = os.getenv("MEILI_MASTER_KEY", "dev-only-meili-key-change-me")
MEILI_TIMEOUT_SECONDS = env_float("MEILI_TIMEOUT_SECONDS", 3.0)

ROUTING_PROVIDER = os.getenv("ROUTING_PROVIDER", "haversine")
OSRM_BASE_URL = os.getenv("OSRM_BASE_URL", "http://localhost:5000")
OSRM_TIMEOUT_SECONDS = env_float("OSRM_TIMEOUT_SECONDS", 3.0)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
STALENESS_DAYS = env_int("STALENESS_DAYS", 14)
DEFAULT_RADIUS_KM = env_float("DEFAULT_RADIUS_KM", 3.0)
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")

MAX_UPLOAD_BYTES = env_int("MAX_UPLOAD_BYTES", 10_000_000)
ALLOWED_AUDIO_TYPES = frozenset(
    env_csv("ALLOWED_AUDIO_TYPES", "audio/webm,audio/mp4,audio/ogg,audio/mpeg,audio/wav")
)
ALLOWED_IMAGE_TYPES = frozenset(
    env_csv("ALLOWED_IMAGE_TYPES", "image/jpeg,image/png,image/webp,image/heic")
)

if GEO_BACKEND not in {"postgres", "redis"}:
    raise ImproperlyConfigured("GEO_BACKEND must be 'postgres' or 'redis'")
if SEARCH_BACKEND not in {"postgres", "meilisearch"}:
    raise ImproperlyConfigured("SEARCH_BACKEND must be 'postgres' or 'meilisearch'")
if ROUTING_PROVIDER not in {"haversine", "osrm"}:
    raise ImproperlyConfigured("ROUTING_PROVIDER must be 'haversine' or 'osrm'")

# Request-body gate: PayloadTooLargeMiddleware rejects unsafe requests whose
# Content-Length exceeds MAX_REQUEST_BODY_BYTES (MAX_UPLOAD_BYTES plus multipart
# overhead) with a 413 envelope before Django parses the body or touches upload
# handlers. FILE_UPLOAD_MAX_MEMORY_SIZE equals that cap so any body that passes
# the gate is kept in memory (never spooled to a temporary file). Requests
# without Content-Length (chunked) bypass the early gate; Django's
# DATA_UPLOAD_MAX_MEMORY_SIZE / handler400 cover the oversized-body case there.
MAX_REQUEST_BODY_BYTES = MAX_UPLOAD_BYTES + 65_536
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_REQUEST_BODY_BYTES + 1_000_000
FILE_UPLOAD_MAX_MEMORY_SIZE = MAX_REQUEST_BODY_BYTES

# --- Logging ----------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "plain",
        }
    },
    "root": {"handlers": ["console"], "level": os.getenv("LOG_LEVEL", "INFO")},
}
