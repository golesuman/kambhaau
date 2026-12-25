"""Real streaming-standby integration tests (require POSTGRES_REPLICA_HOST).

Uses ``django_db(transaction=True)`` so primary writes actually commit and are
streamed to the standby (a regular TestCase transaction would never replicate).
The replica test points the ``replica`` connection alias at the replicated test
database on the standby for the duration of the test.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any, TypeVar

import pytest
from django.conf import settings
from django.db import connections, router
from django.test.utils import CaptureQueriesContext

from catalog.models import Shop
from tests.integration import integration_skip_reason, replica_skip_reason

T = TypeVar("T")

_INTEGRATION_REASON = integration_skip_reason()
_REPLICA_REASON = replica_skip_reason()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.replica,
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        _INTEGRATION_REASON is not None, reason=_INTEGRATION_REASON or ""
    ),
    pytest.mark.skipif(_REPLICA_REASON is not None, reason=_REPLICA_REASON or ""),
]


def _scalar(connection: Any, sql: str) -> Any:
    with connection.cursor() as cursor:
        cursor.execute(sql)
        row = cursor.fetchone()
    return row[0] if row else None


def _wait_until(
    predicate: Callable[[], T], timeout: float = 15.0, interval: float = 0.2
) -> T:
    """Poll until ``predicate`` is truthy (bounded; replication can lag briefly)."""
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
        except Exception as exc:  # the standby database/rows may still be catching up
            last_error = exc
        else:
            if value:
                return value
        time.sleep(interval)
    raise AssertionError(
        f"condition not met within {timeout}s (last error: {last_error!r})"
    )


def test_replica_streams_and_router_reads_hit_standby_while_writes_stay_primary(
    django_db_blocker,
) -> None:
    assert "replica" in settings.DATABASES
    assert "config.routers.PrimaryReplicaRouter" in settings.DATABASE_ROUTERS
    assert router.db_for_read(Shop) == "replica"
    assert router.db_for_write(Shop) == "default"

    # Streaming check is cluster-wide; query it from the primary test DB.
    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT state, sync_state FROM pg_stat_replication")
        replication_rows = cursor.fetchall()
    assert any(
        state == "streaming" for state, _sync_state in replication_rows
    ), replication_rows

    default_db_name = connections["default"].settings_dict["NAME"]

    with django_db_blocker.unblock():
        replica = connections["replica"]
        original_name = replica.settings_dict["NAME"]
        try:
            replica.close()
            # Read the replicated test database on the standby for this test.
            replica.settings_dict["NAME"] = default_db_name
            _wait_until(
                lambda: _scalar(replica, "SELECT to_regclass('public.shops')")
                is not None
            )
            assert _scalar(replica, "SELECT pg_is_in_recovery()") is True

            created = Shop.objects.register(
                name="Replica Read Shop",
                ward_or_area="Jawalakhel",
                lat=27.671,
                lng=85.321,
            )
            assert Shop.objects.using("default").filter(pk=created.pk).exists()
            _wait_until(
                lambda: Shop.objects.using("replica").filter(pk=created.pk).exists()
            )

            # Router-selected nearby read runs on the standby connection.
            with CaptureQueriesContext(replica) as replica_queries:
                nearby = Shop.objects.active().nearby(27.67, 85.32, 3.0)
            assert str(created.id) in {str(shop.id) for shop in nearby}
            assert len(replica_queries) > 0

            # A plain router-selected ORM read hits the standby, not the primary.
            with CaptureQueriesContext(connections["default"]) as primary_queries:
                router_read = Shop.objects.filter(pk=created.pk).first()
            assert router_read is not None
            assert router_read.name == "Replica Read Shop"
            assert len(primary_queries) == 0

            # Writes resolve to the primary and never touch the standby.
            with CaptureQueriesContext(replica) as write_replica_queries:
                written = Shop.objects.register(
                    name="Primary Only Shop",
                    ward_or_area=None,
                    lat=27.672,
                    lng=85.322,
                )
            assert len(write_replica_queries) == 0
            assert Shop.objects.using("default").filter(pk=written.pk).exists()
        finally:
            replica.close()
            replica.settings_dict["NAME"] = original_name
