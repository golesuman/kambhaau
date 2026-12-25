"""Real-PostgreSQL integration tests (opt-in; skipped by the default pytest run).

Run against a reachable PostgreSQL primary (see README) with::

    POSTGRES_HOST=localhost DJANGO_SETTINGS_MODULE=config.settings.integration \\
        .venv/bin/python -m pytest -m integration

or ``INTEGRATION_DB=1`` instead of ``POSTGRES_HOST``. The default run uses
``config.settings.test`` (SQLite) and auto-skips everything in this package.
Replica tests additionally need ``POSTGRES_REPLICA_HOST`` (a streaming standby).
"""

from __future__ import annotations

import os

from django.conf import settings

_INTEGRATION_HINT = (
    "PostgreSQL integration tests require POSTGRES_HOST (or INTEGRATION_DB=1) "
    "and DJANGO_SETTINGS_MODULE=config.settings.integration; see README"
)


def integration_skip_reason() -> str | None:
    if not (os.environ.get("POSTGRES_HOST") or os.environ.get("INTEGRATION_DB") == "1"):
        return _INTEGRATION_HINT
    engine = settings.DATABASES["default"]["ENGINE"]
    if "postgresql" not in engine:
        return (
            "PostgreSQL integration tests need DJANGO_SETTINGS_MODULE="
            "config.settings.integration (active default DB is not PostgreSQL); "
            "see README"
        )
    return None


def replica_skip_reason() -> str | None:
    reason = integration_skip_reason()
    if reason is not None:
        return reason
    if not os.environ.get("POSTGRES_REPLICA_HOST", "").strip():
        return (
            "Replica integration tests need POSTGRES_REPLICA_HOST pointing at a "
            "streaming standby (see README)"
        )
    return None
