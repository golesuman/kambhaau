"""Settings-split tests: database builder, replica opt-in, fail-closed secrets."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from config.settings.base import BASE_DIR, build_databases

_STRIPPED_ENV_KEYS = {
    "DJANGO_SETTINGS_MODULE",
    "DJANGO_SECRET_KEY",
    "DJANGO_ALLOWED_HOSTS",
    "DJANGO_DEBUG",
    "ALLOW_INSECURE_DEV",
    "ADMIN_TOKEN",
    "POSTGRES_REPLICA_HOST",
    "POSTGRES_REPLICA_PORT",
    "POSTGRES_REPLICA_DB",
    "POSTGRES_REPLICA_USER",
    "POSTGRES_REPLICA_PASSWORD",
    "CELERY_BROKER_URL",
    "CELERY_RESULT_BACKEND",
    "CELERY_TASK_ALWAYS_EAGER",
    "CELERY_TASK_EAGER_PROPAGATES",
    "OUTBOX_MAX_ATTEMPTS",
    "OUTBOX_CLAIM_TIMEOUT_SECONDS",
    "OUTBOX_POLL_INTERVAL_SECONDS",
    "OUTBOX_BATCH_SIZE",
    "OUTBOX_MAX_BACKOFF_SECONDS",
    "OUTBOX_RETENTION_DAYS",
    "OUTBOX_FAILED_RETENTION_DAYS",
    "INGEST_STUCK_MINUTES",
    "IDEMPOTENCY_TTL_HOURS",
    "IDEMPOTENCY_LOCK_TIMEOUT_SECONDS",
}

GOOD_SECRET = "ci-only-secret-key-0123456789abcdef0123456789abcdef"
GOOD_ADMIN_TOKEN = "ci-only-admin-token-0123456789abcdef"


def _run_settings_probe(
    settings_module: str, extra_env: dict[str, str]
) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key not in _STRIPPED_ENV_KEYS}
    env.update(extra_env)
    env["DJANGO_SETTINGS_MODULE"] = settings_module
    code = (
        "import django; django.setup();"
        "from django.conf import settings;"
        "print(sorted(settings.DATABASES));"
        "print(settings.DATABASE_ROUTERS);"
        "print(settings.DEBUG);"
        "print(settings.ALLOW_INSECURE_DEV)"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=BASE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _probe_lines(result: subprocess.CompletedProcess) -> list[str]:
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()


def _prod_env(**overrides: str) -> dict[str, str]:
    env = {
        "DJANGO_SECRET_KEY": GOOD_SECRET,
        "ADMIN_TOKEN": GOOD_ADMIN_TOKEN,
        "DJANGO_ALLOWED_HOSTS": "api.example.test,127.0.0.1",
    }
    env.update(overrides)
    return env


def _env_example_value(key: str) -> str:
    for line in (BASE_DIR / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"{key} missing from .env.example")


# --- build_databases unit tests ---------------------------------------------
def test_build_databases_without_replica_has_only_default() -> None:
    databases = build_databases({"POSTGRES_PASSWORD": "secret"})
    assert set(databases) == {"default"}
    default = databases["default"]
    assert default["ENGINE"] == "django.db.backends.postgresql"
    assert default["HOST"] == "localhost"
    assert default["OPTIONS"]["options"] == "-c pg_trgm.similarity_threshold=0.25"
    assert default["OPTIONS"]["pool"] == {
        "min_size": 5,
        "max_size": 10,
        "timeout": 30.0,
    }
    # Django's psycopg pool rejects persistent connections (CONN_MAX_AGE > 0).
    assert default["CONN_MAX_AGE"] == 0


def test_build_databases_without_pool_honours_conn_max_age() -> None:
    databases = build_databases(
        {"DB_POOL_ENABLED": "false", "CONN_MAX_AGE": "45", "POSTGRES_PASSWORD": "x"}
    )
    default = databases["default"]
    assert "pool" not in default["OPTIONS"]
    assert default["CONN_MAX_AGE"] == 45


def test_build_databases_replica_falls_back_to_primary_settings() -> None:
    databases = build_databases(
        {
            "POSTGRES_HOST": "postgres-primary",
            "POSTGRES_PORT": "5433",
            "POSTGRES_DB": "kam",
            "POSTGRES_USER": "app",
            "POSTGRES_PASSWORD": "app-secret",
            "POSTGRES_REPLICA_HOST": "postgres-replica",
            "DB_POOL_SIZE": "4",
            "DB_MAX_OVERFLOW": "2",
            "DB_REPLICA_POOL_SIZE": "2",
        }
    )
    assert set(databases) == {"default", "replica"}
    replica = databases["replica"]
    assert replica["ENGINE"] == "django.db.backends.postgresql"
    assert replica["HOST"] == "postgres-replica"
    assert replica["PORT"] == "5432"
    assert replica["NAME"] == "kam"
    assert replica["USER"] == "app"
    assert replica["PASSWORD"] == "app-secret"
    assert replica["OPTIONS"]["options"] == "-c pg_trgm.similarity_threshold=0.25"
    assert replica["OPTIONS"]["pool"] == {
        "min_size": 2,
        "max_size": 7,  # 2 + default DB_REPLICA_MAX_OVERFLOW (5)
        "timeout": 30.0,
    }
    assert databases["default"]["HOST"] == "postgres-primary"
    assert databases["default"]["PORT"] == "5433"
    assert databases["default"]["OPTIONS"]["pool"] == {
        "min_size": 4,
        "max_size": 6,
        "timeout": 30.0,
    }


def test_build_databases_replica_supports_explicit_overrides() -> None:
    databases = build_databases(
        {
            "POSTGRES_DB": "kam",
            "POSTGRES_USER": "app",
            "POSTGRES_PASSWORD": "app-secret",
            "POSTGRES_REPLICA_HOST": "managed-replica.db.example",
            "POSTGRES_REPLICA_PORT": "6432",
            "POSTGRES_REPLICA_DB": "kam_ro",
            "POSTGRES_REPLICA_USER": "reader",
            "POSTGRES_REPLICA_PASSWORD": "reader-secret",
            "DB_POOL_ENABLED": "false",
        }
    )
    replica = databases["replica"]
    assert replica["HOST"] == "managed-replica.db.example"
    assert replica["PORT"] == "6432"
    assert replica["NAME"] == "kam_ro"
    assert replica["USER"] == "reader"
    assert replica["PASSWORD"] == "reader-secret"
    assert "pool" not in replica["OPTIONS"]
    assert "pool" not in databases["default"]["OPTIONS"]


def test_build_databases_sqlite_ignores_replica_env() -> None:
    databases = build_databases(
        {
            "DJANGO_DB_ENGINE": "django.db.backends.sqlite3",
            "POSTGRES_REPLICA_HOST": "postgres-replica",
        }
    )
    assert set(databases) == {"default"}
    assert databases["default"]["ENGINE"] == "django.db.backends.sqlite3"


def _probe_settings_values(
    settings_module: str, extra_env: dict[str, str], names: list[str]
) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _STRIPPED_ENV_KEYS}
    env.update(extra_env)
    env["DJANGO_SETTINGS_MODULE"] = settings_module
    prints = ";".join(
        f"print({name!r} + '=' + repr(getattr(settings, {name!r})))" for name in names
    )
    code = (
        "import django; django.setup();"
        "from django.conf import settings;"
        f"{prints}"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=BASE_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    values: dict[str, str] = {}
    for line in result.stdout.strip().splitlines():
        name, _, value = line.partition("=")
        values[name] = value
    return values


# --- Background processing (Celery + outbox) settings -----------------------
_CELERY_KNOBS = [
    "CELERY_BROKER_URL",
    "CELERY_RESULT_BACKEND",
    "CELERY_TASK_IGNORE_RESULT",
    "CELERY_TASK_ALWAYS_EAGER",
    "CELERY_TASK_EAGER_PROPAGATES",
    "CELERY_BROKER_TRANSPORT_OPTIONS",
    "CELERY_TIMEZONE",
    "CELERY_TASK_ACKS_LATE",
    "CELERY_TASK_REJECT_ON_WORKER_LOST",
    "CELERY_WORKER_PREFETCH_MULTIPLIER",
    "CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP",
    "CELERY_TASK_TRACK_STARTED",
]
_IDEMPOTENCY_KNOBS = ["IDEMPOTENCY_TTL_HOURS", "IDEMPOTENCY_LOCK_TIMEOUT_SECONDS"]


def test_local_celery_defaults_to_eager_redis_broker_and_localhost() -> None:
    values = _probe_settings_values(
        "config.settings.local",
        {"DJANGO_SECRET_KEY": GOOD_SECRET},
        _CELERY_KNOBS
        + ["OUTBOX_MAX_ATTEMPTS", "INGEST_STUCK_MINUTES"]
        + _IDEMPOTENCY_KNOBS,
    )
    assert values["CELERY_BROKER_URL"] == "'redis://localhost:6379/1'"
    assert values["CELERY_RESULT_BACKEND"] == "None"
    assert values["CELERY_TASK_IGNORE_RESULT"] == "True"
    assert values["CELERY_TASK_ALWAYS_EAGER"] == "True"
    assert values["CELERY_TASK_EAGER_PROPAGATES"] == "True"
    assert values["CELERY_BROKER_TRANSPORT_OPTIONS"] == "{'visibility_timeout': 3600}"
    assert values["CELERY_TIMEZONE"] == "'UTC'"
    assert values["CELERY_TASK_ACKS_LATE"] == "True"
    assert values["CELERY_TASK_REJECT_ON_WORKER_LOST"] == "True"
    assert values["CELERY_WORKER_PREFETCH_MULTIPLIER"] == "1"
    assert values["CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP"] == "True"
    assert values["CELERY_TASK_TRACK_STARTED"] == "True"
    assert values["OUTBOX_MAX_ATTEMPTS"] == "5"
    assert values["INGEST_STUCK_MINUTES"] == "15"
    assert values["IDEMPOTENCY_TTL_HOURS"] == "24"
    assert values["IDEMPOTENCY_LOCK_TIMEOUT_SECONDS"] == "60"


def test_local_celery_env_overrides_accept_rabbitmq_and_result_backend() -> None:
    values = _probe_settings_values(
        "config.settings.local",
        {
            "DJANGO_SECRET_KEY": GOOD_SECRET,
            "CELERY_BROKER_URL": "amqp://kambhaau:secret@rabbitmq:5672//",
            "CELERY_TASK_ALWAYS_EAGER": "false",
            "CELERY_RESULT_BACKEND": "redis://localhost:6379/2",
            "OUTBOX_MAX_ATTEMPTS": "7",
            "INGEST_STUCK_MINUTES": "20",
        },
        [
            "CELERY_BROKER_URL",
            "CELERY_RESULT_BACKEND",
            "CELERY_TASK_IGNORE_RESULT",
            "CELERY_TASK_ALWAYS_EAGER",
            "CELERY_BROKER_TRANSPORT_OPTIONS",
            "OUTBOX_MAX_ATTEMPTS",
            "INGEST_STUCK_MINUTES",
        ],
    )
    assert values["CELERY_BROKER_URL"] == "'amqp://kambhaau:secret@rabbitmq:5672//'"
    assert values["CELERY_RESULT_BACKEND"] == "'redis://localhost:6379/2'"
    assert values["CELERY_TASK_IGNORE_RESULT"] == "False"
    assert values["CELERY_TASK_ALWAYS_EAGER"] == "False"
    # Redis-only transport options are omitted for AMQP so RabbitMQ is unchanged.
    assert values["CELERY_BROKER_TRANSPORT_OPTIONS"] == "{}"
    assert values["OUTBOX_MAX_ATTEMPTS"] == "7"
    assert values["INGEST_STUCK_MINUTES"] == "20"


def test_production_celery_defaults_to_non_eager_with_redis_broker() -> None:
    values = _probe_settings_values(
        "config.settings.production",
        _prod_env(),
        _CELERY_KNOBS + _IDEMPOTENCY_KNOBS,
    )
    assert values["CELERY_BROKER_URL"] == "'redis://localhost:6379/1'"
    assert values["CELERY_RESULT_BACKEND"] == "None"
    assert values["CELERY_TASK_IGNORE_RESULT"] == "True"
    assert values["CELERY_TASK_ALWAYS_EAGER"] == "False"
    assert values["CELERY_TASK_EAGER_PROPAGATES"] == "False"
    assert values["CELERY_BROKER_TRANSPORT_OPTIONS"] == "{'visibility_timeout': 3600}"
    assert values["IDEMPOTENCY_TTL_HOURS"] == "24"
    assert values["IDEMPOTENCY_LOCK_TIMEOUT_SECONDS"] == "60"


def test_production_forces_eager_off_ignoring_env() -> None:
    values = _probe_settings_values(
        "config.settings.production",
        _prod_env(CELERY_TASK_ALWAYS_EAGER="true"),
        ["CELERY_TASK_ALWAYS_EAGER"],
    )
    assert values["CELERY_TASK_ALWAYS_EAGER"] == "False"


def test_production_celery_accepts_amqp_broker_env() -> None:
    values = _probe_settings_values(
        "config.settings.production",
        _prod_env(CELERY_BROKER_URL="amqp://user:pass@rabbitmq:5672//"),
        ["CELERY_BROKER_URL", "CELERY_BROKER_TRANSPORT_OPTIONS", "CELERY_TASK_ALWAYS_EAGER"],
    )
    assert values["CELERY_BROKER_URL"] == "'amqp://user:pass@rabbitmq:5672//'"
    assert values["CELERY_BROKER_TRANSPORT_OPTIONS"] == "{}"
    assert values["CELERY_TASK_ALWAYS_EAGER"] == "False"


def test_test_settings_pin_celery_eager_and_outbox_knobs() -> None:
    values = _probe_settings_values(
        "config.settings.test",
        {
            "CELERY_TASK_ALWAYS_EAGER": "false",
            "CELERY_BROKER_URL": "redis://elsewhere:6379/9",
            "OUTBOX_MAX_ATTEMPTS": "99",
            "IDEMPOTENCY_TTL_HOURS": "1",
            "IDEMPOTENCY_LOCK_TIMEOUT_SECONDS": "1",
        },
        [
            "CELERY_BROKER_URL",
            "CELERY_RESULT_BACKEND",
            "CELERY_TASK_IGNORE_RESULT",
            "CELERY_TASK_ALWAYS_EAGER",
            "CELERY_TASK_EAGER_PROPAGATES",
            "CELERY_BROKER_TRANSPORT_OPTIONS",
            "OUTBOX_MAX_ATTEMPTS",
            "OUTBOX_CLAIM_TIMEOUT_SECONDS",
            "OUTBOX_POLL_INTERVAL_SECONDS",
            "OUTBOX_BATCH_SIZE",
            "OUTBOX_MAX_BACKOFF_SECONDS",
            "OUTBOX_RETENTION_DAYS",
            "OUTBOX_FAILED_RETENTION_DAYS",
            "INGEST_STUCK_MINUTES",
            "IDEMPOTENCY_TTL_HOURS",
            "IDEMPOTENCY_LOCK_TIMEOUT_SECONDS",
        ],
    )
    assert values["CELERY_BROKER_URL"] == "'memory://'"
    assert values["CELERY_RESULT_BACKEND"] == "None"
    assert values["CELERY_TASK_IGNORE_RESULT"] == "True"
    assert values["CELERY_TASK_ALWAYS_EAGER"] == "True"
    assert values["CELERY_TASK_EAGER_PROPAGATES"] == "True"
    assert values["CELERY_BROKER_TRANSPORT_OPTIONS"] == "{}"
    assert values["OUTBOX_MAX_ATTEMPTS"] == "5"
    assert values["OUTBOX_CLAIM_TIMEOUT_SECONDS"] == "60"
    assert values["OUTBOX_POLL_INTERVAL_SECONDS"] == "1.0"
    assert values["OUTBOX_BATCH_SIZE"] == "100"
    assert values["OUTBOX_MAX_BACKOFF_SECONDS"] == "3600"
    assert values["OUTBOX_RETENTION_DAYS"] == "7"
    assert values["OUTBOX_FAILED_RETENTION_DAYS"] == "30"
    assert values["INGEST_STUCK_MINUTES"] == "15"
    assert values["IDEMPOTENCY_TTL_HOURS"] == "24"
    assert values["IDEMPOTENCY_LOCK_TIMEOUT_SECONDS"] == "60"


# --- Environment modules ----------------------------------------------------
def test_local_settings_fail_fast_without_explicit_dev_opt_in() -> None:
    result = _run_settings_probe("config.settings.local", {})
    assert result.returncode != 0
    assert "DJANGO_SECRET_KEY" in result.stderr
    assert "ALLOW_INSECURE_DEV" in result.stderr


def test_local_settings_with_explicit_opt_in_are_single_db_and_ignore_replica_env() -> None:
    lines = _probe_lines(
        _run_settings_probe(
            "config.settings.local",
            {"ALLOW_INSECURE_DEV": "true", "POSTGRES_REPLICA_HOST": "postgres-replica"},
        )
    )
    assert lines[0] == "['default']"
    assert lines[1] == "[]"
    assert lines[2] == "True"
    assert lines[3] == "True"


def test_local_settings_with_explicit_secret_stay_secure() -> None:
    lines = _probe_lines(
        _run_settings_probe(
            "config.settings.local",
            {"DJANGO_SECRET_KEY": GOOD_SECRET, "POSTGRES_REPLICA_HOST": "postgres-replica"},
        )
    )
    assert lines[0] == "['default']"
    assert lines[1] == "[]"
    assert lines[2] == "True"
    assert lines[3] == "False"


def test_test_settings_are_single_db() -> None:
    lines = _probe_lines(
        _run_settings_probe(
            "config.settings.test", {"POSTGRES_REPLICA_HOST": "postgres-replica"}
        )
    )
    assert lines[0] == "['default']"
    assert lines[1] == "[]"
    assert lines[2] == "False"
    assert lines[3] == "True"


def test_production_without_replica_env_has_no_router() -> None:
    lines = _probe_lines(_run_settings_probe("config.settings.production", _prod_env()))
    assert lines[0] == "['default']"
    assert lines[1] == "[]"
    assert lines[2] == "False"
    assert lines[3] == "False"


def test_production_with_replica_env_adds_alias_and_router() -> None:
    lines = _probe_lines(
        _run_settings_probe(
            "config.settings.production",
            _prod_env(POSTGRES_REPLICA_HOST="postgres-replica"),
        )
    )
    assert lines[0] == "['default', 'replica']"
    assert "PrimaryReplicaRouter" in lines[1]
    assert lines[2] == "False"
    assert lines[3] == "False"


def test_production_ignores_allow_insecure_dev_env() -> None:
    lines = _probe_lines(
        _run_settings_probe(
            "config.settings.production", _prod_env(ALLOW_INSECURE_DEV="true")
        )
    )
    assert lines[3] == "False"


def test_production_fails_fast_without_secret_key() -> None:
    result = _run_settings_probe(
        "config.settings.production",
        {"ADMIN_TOKEN": GOOD_ADMIN_TOKEN, "DJANGO_ALLOWED_HOSTS": "api.example.test"},
    )
    assert result.returncode != 0
    assert "DJANGO_SECRET_KEY" in result.stderr


def test_production_rejects_placeholder_secret_keys() -> None:
    placeholders = (
        "CHANGE-ME-django-secret-key-openssl-rand-hex-32",
        "change-me-django-secret-key-openssl-rand-hex-32",  # case-insensitive
        "dev-only-insecure-key-change-me-local-0123456789",
    )
    for placeholder in placeholders:
        result = _run_settings_probe(
            "config.settings.production",
            _prod_env(DJANGO_SECRET_KEY=placeholder),
        )
        assert result.returncode != 0, placeholder
        assert "DJANGO_SECRET_KEY" in result.stderr
        assert "rejected" in result.stderr


@pytest.mark.parametrize(
    "marker",
    ["changeme", "dev-only", "example", "placeholder", "insecure", "todo"],
)
def test_production_rejects_marker_words_in_secret_key(marker: str) -> None:
    result = _run_settings_probe(
        "config.settings.production",
        _prod_env(DJANGO_SECRET_KEY=f"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-{marker}-bb"),
    )
    assert result.returncode != 0
    assert "DJANGO_SECRET_KEY" in result.stderr


def test_production_rejects_short_secret_key() -> None:
    result = _run_settings_probe(
        "config.settings.production", _prod_env(DJANGO_SECRET_KEY="short-secret-key")
    )
    assert result.returncode != 0
    assert "DJANGO_SECRET_KEY" in result.stderr


def test_production_rejects_demo_values_from_env_example() -> None:
    demo_secret = _env_example_value("DJANGO_SECRET_KEY")
    demo_admin = _env_example_value("ADMIN_TOKEN")
    secret_result = _run_settings_probe(
        "config.settings.production", _prod_env(DJANGO_SECRET_KEY=demo_secret)
    )
    assert secret_result.returncode != 0
    assert "DJANGO_SECRET_KEY" in secret_result.stderr

    admin_result = _run_settings_probe(
        "config.settings.production", _prod_env(ADMIN_TOKEN=demo_admin)
    )
    assert admin_result.returncode != 0
    assert "ADMIN_TOKEN" in admin_result.stderr


def test_production_requires_admin_token() -> None:
    missing = _run_settings_probe(
        "config.settings.production",
        {
            "DJANGO_SECRET_KEY": GOOD_SECRET,
            "DJANGO_ALLOWED_HOSTS": "api.example.test",
        },
    )
    assert missing.returncode != 0
    assert "ADMIN_TOKEN" in missing.stderr

    short = _run_settings_probe(
        "config.settings.production", _prod_env(ADMIN_TOKEN="short-token")
    )
    assert short.returncode != 0
    assert "ADMIN_TOKEN" in short.stderr

    placeholder = _run_settings_probe(
        "config.settings.production",
        _prod_env(ADMIN_TOKEN="CHANGE-ME-admin-token-openssl-rand-hex-24"),
    )
    assert placeholder.returncode != 0
    assert "ADMIN_TOKEN" in placeholder.stderr


def test_production_fails_fast_without_allowed_hosts() -> None:
    result = _run_settings_probe(
        "config.settings.production",
        {"DJANGO_SECRET_KEY": GOOD_SECRET, "ADMIN_TOKEN": GOOD_ADMIN_TOKEN},
    )
    assert result.returncode != 0
    assert "DJANGO_ALLOWED_HOSTS" in result.stderr


def test_production_rejects_wildcard_allowed_hosts() -> None:
    result = _run_settings_probe(
        "config.settings.production", _prod_env(DJANGO_ALLOWED_HOSTS="*")
    )
    assert result.returncode != 0
    assert "must not contain '*'" in result.stderr
