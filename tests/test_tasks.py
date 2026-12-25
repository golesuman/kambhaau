"""Celery background tasks + async ingestion/outbox wiring (no broker needed)."""

from __future__ import annotations

import json
import math
from datetime import timedelta

import pytest
from django.utils import timezone

from catalog.ids import new_uuid
from catalog.models import IngestionJob, PriceHistory, Shop, ShopPrice
from outbox.enums import RelayCounts
from outbox.models import OutboxEvent
from outbox.relay import publish_outbox_batch
from services.maintenance import STUCK_PROCESSING_ERROR_MESSAGE
from services.tasks import (
    process_ingestion,
    purge_ingest_jobs_task,
    sync_shop_geo,
)
from tests.conftest import make_product, make_shop, make_user, success_data
from tests.test_ingest import transcript, upload_image, upload_voice

pytestmark = pytest.mark.django_db


class FakeGeo:
    def __init__(self, *, fail: bool = False) -> None:
        self.added: list[tuple] = []
        self.fail = fail

    def add_shop(self, *args) -> None:
        if self.fail:
            raise RuntimeError("redis down")
        self.added.append(args)


def _counts(
    *, claimed: int = 0, published: int = 0, retried: int = 0, failed: int = 0
) -> RelayCounts:
    return RelayCounts(
        claimed=claimed, published=published, retried=retried, failed=failed
    )


def _upload_async(client, settings, payload: bytes | None = None, *, shop_id=None):
    settings.CELERY_TASK_ALWAYS_EAGER = False
    shop = make_shop("Async Shop")
    response = upload_voice(
        client, payload, shop_id=shop_id if shop_id is not None else str(shop.id)
    )
    assert response.status_code == 202
    return success_data(response)["job_id"], shop


# --- Async ingestion: request path -----------------------------------------
def test_upload_without_eager_stages_job_and_pending_outbox_event(
    client, settings, monkeypatch
) -> None:
    dispatched: list[str] = []
    monkeypatch.setattr(
        "services.tasks.process_ingestion.delay",
        lambda job_id: dispatched.append(job_id),
    )
    rice = make_product("Jeera Masino Rice", aliases=[])
    job_id, shop = _upload_async(client, settings)

    body_job = IngestionJob.objects.get(pk=job_id)
    assert body_job.status == "pending"
    assert body_job.shop_id == shop.id
    assert body_job.raw_extracted_json is None
    assert body_job.committed_at is None
    assert body_job.error_message is None

    # Staged candidates are redacted before storage; PII never reaches the DB.
    staged = body_job.pending_input_json
    assert isinstance(staged, list) and len(staged) == 1
    assert "[PHONE_REDACTED]" in staged[0]["raw_name"]
    assert "9841234567" not in json.dumps(staged, ensure_ascii=False)
    assert staged[0]["price_npr"] == 125.5
    assert staged[0]["qty"] == 2.0

    events = list(OutboxEvent.objects.all())
    assert len(events) == 1
    event = events[0]
    assert event.event_type == "ingestion.requested"
    assert event.aggregate_type == "ingestion_job"
    assert event.aggregate_id == body_job.id
    assert event.payload == {"job_id": job_id}
    assert event.dedupe_key == f"ingestion.requested:{job_id}"
    assert event.published_at is None
    assert event.failed_at is None
    assert event.claimed_at is None
    assert event.attempts == 0

    # Nothing was processed inline and nothing was sent to Celery.
    assert dispatched == []
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0

    pending = client.get(f"/api/v1/ingest/jobs/{job_id}")
    assert pending.status_code == 200
    payload = success_data(pending)
    assert payload["status"] == "pending"
    assert payload["items"] == []
    assert payload["error_message"] is None

    # Confirm is rejected while the job is still pending.
    confirm = client.post(
        f"/api/v1/ingest/jobs/{job_id}/confirm",
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert confirm.status_code == 422
    assert ShopPrice.objects.count() == 0


def test_image_upload_without_eager_also_stages_pending_job(client, settings, monkeypatch) -> None:
    monkeypatch.setattr("services.tasks.process_ingestion.delay", lambda job_id: None)
    settings.CELERY_TASK_ALWAYS_EAGER = False
    shop = make_shop("Async Image Shop")
    response = upload_image(
        client, transcript(), input_type="shelf_photo", shop_id=str(shop.id)
    )
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    job = IngestionJob.objects.get(pk=job_id)
    assert job.status == "pending"
    assert job.input_type == "shelf_photo"
    assert job.pending_input_json
    assert OutboxEvent.objects.filter(aggregate_id=job.id).count() == 1


def test_eager_relay_failure_keeps_committed_request_successful(
    client, monkeypatch, caplog
) -> None:
    shop = make_shop("Relay Failure Shop")

    def boom(*args, **kwargs):
        raise RuntimeError("secondary database failure")

    monkeypatch.setattr("outbox.relay.publish_outbox_batch", boom)
    with caplog.at_level("WARNING", logger="outbox.relay"):
        response = upload_voice(client, transcript(), shop_id=str(shop.id))

    # The job + outbox row committed before the eager pass; the relay failure is
    # logged and the row stays pending instead of turning the request into a 500.
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    assert IngestionJob.objects.get(pk=job_id).status == "pending"
    event = OutboxEvent.objects.get()
    assert event.published_at is None
    assert event.attempts == 0
    assert "outbox.eager_relay_failed" in caplog.text


def test_stage_candidates_drops_nested_and_unknown_values() -> None:
    from services.ingest import stage_candidates

    payload = json.dumps(
        [
            {
                "raw_name": ["9841234567"],
                "normalized_name": {"secret": "9841234567"},
                "brand": {"nested": "9841234567"},
                "unit_value": [1, 2],
                "unit_type": "kg",
                "qty": 1,
                "price_npr": 10,
                "metadata": {"phone": "9841234567"},
                "note": "call 9841234567",
            }
        ]
    ).encode()
    staged = stage_candidates(payload)
    # Only known flat scalar keys survive; nested values/unknown keys are dropped.
    assert staged == [{"unit_type": "kg", "qty": 1, "price_npr": 10}]
    assert "9841234567" not in json.dumps(staged)


def test_upload_rolls_back_job_when_outbox_enqueue_fails(client, monkeypatch) -> None:
    shop = make_shop("Atomic Shop")

    def boom(self, *args, **kwargs):
        raise RuntimeError("outbox insert failed")

    monkeypatch.setattr("outbox.managers.OutboxEventQuerySet.enqueue", boom)
    with pytest.raises(RuntimeError, match="outbox insert failed"):
        upload_voice(client, transcript(), shop_id=str(shop.id))

    assert IngestionJob.objects.count() == 0
    assert OutboxEvent.objects.count() == 0


def test_eager_upload_relays_inline_and_publishes_the_event(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Eager Shop")
    response = upload_voice(client, transcript(), shop_id=str(shop.id))
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]

    job = IngestionJob.objects.get(pk=job_id)
    assert job.status == "needs_review"
    assert job.pending_input_json is None
    event = OutboxEvent.objects.get()
    assert event.event_type == "ingestion.requested"
    assert event.published_at is not None
    assert event.claimed_at is None
    assert event.attempts == 0
    # The eager path still uses the worker logic (matching runs in the task).
    assert job.raw_extracted_json[0]["raw_name"].startswith("call [PHONE_REDACTED]")
    # The same deterministic result as the old inline path: confirm works.
    confirm = client.post(
        f"/api/v1/ingest/jobs/{job_id}/confirm",
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert confirm.status_code == 200


# --- Async ingestion: relay -> worker --------------------------------------
def test_relay_publishes_then_worker_completes_job_and_duplicate_is_noop(
    client, settings, monkeypatch
) -> None:
    dispatched: list[str] = []
    monkeypatch.setattr(
        "services.tasks.process_ingestion.delay",
        lambda job_id: dispatched.append(job_id),
    )
    make_product("Jeera Masino Rice", aliases=[])
    job_id, _shop = _upload_async(client, settings)
    event = OutboxEvent.objects.get()

    counts = publish_outbox_batch()
    assert counts == _counts(claimed=1, published=1, retried=0, failed=0)
    assert dispatched == [job_id]
    event.refresh_from_db()
    assert event.published_at is not None
    assert event.claimed_at is None
    assert event.attempts == 0

    # Publishing only enqueued the task; the worker has not run yet.
    job = IngestionJob.objects.get(pk=job_id)
    assert job.status == "pending"
    assert job.pending_input_json is not None
    assert success_data(client.get(f"/api/v1/ingest/jobs/{job_id}"))["status"] == "pending"

    result = process_ingestion(job_id)  # direct task-function call
    assert result == {"job_id": job_id, "status": "needs_review", "processed": True}
    job.refresh_from_db()
    assert job.status == "needs_review"
    assert job.pending_input_json is None
    stored = job.raw_extracted_json
    assert isinstance(stored, list) and len(stored) == 1
    assert "[PHONE_REDACTED]" in stored[0]["raw_name"]
    assert "9841234567" not in json.dumps(stored, ensure_ascii=False)
    assert stored[0]["price_npr"] == 125.5
    assert stored[0]["confidence"] != 0.99  # client confidence ignored
    assert ShopPrice.objects.count() == 0  # still only written by confirm

    completed = success_data(client.get(f"/api/v1/ingest/jobs/{job_id}"))
    assert completed["status"] == "needs_review"
    assert len(completed["items"]) == 1
    assert completed["items"][0]["raw_name"] == stored[0]["raw_name"]

    # Duplicate delivery is a no-op: terminal jobs are never reprocessed.
    again = process_ingestion(job_id)
    assert again == {"job_id": job_id, "status": "needs_review", "processed": False}
    job.refresh_from_db()
    assert job.raw_extracted_json == stored
    assert job.status == "needs_review"


@pytest.mark.parametrize(
    ("payload", "content_type", "name", "expected_error"),
    [
        (json.dumps([{"raw_name": "Rice"}]).encode(), "application/json", "note.json", "extraction failed: ValueError"),
        (b"not-json", "audio/webm", "note.webm", "extraction produced no line items"),
        (b"[]", "audio/webm", "note.webm", "extraction produced no line items"),
    ],
)
def test_worker_marks_invalid_staged_input_failed(
    client, settings, monkeypatch, payload, content_type, name, expected_error
) -> None:
    dispatched: list[str] = []
    monkeypatch.setattr(
        "services.tasks.process_ingestion.delay",
        lambda job_id: dispatched.append(job_id),
    )
    settings.CELERY_TASK_ALWAYS_EAGER = False
    shop = make_shop("Bad Input Shop")
    response = upload_voice(
        client, payload, content_type=content_type, name=name, shop_id=str(shop.id)
    )
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    assert IngestionJob.objects.get(pk=job_id).status == "pending"

    result = process_ingestion(job_id)

    assert result == {"job_id": job_id, "status": "failed", "processed": True}
    job = IngestionJob.objects.get(pk=job_id)
    assert job.status == "failed"
    assert job.error_message == expected_error
    assert job.raw_extracted_json == []
    assert job.pending_input_json is None
    confirm = client.post(
        f"/api/v1/ingest/jobs/{job_id}/confirm", {"resolutions": []}, format="json"
    )
    assert confirm.status_code == 422
    assert ShopPrice.objects.count() == 0


def test_worker_retries_transient_errors_then_marks_job_failed(
    client, settings, monkeypatch
) -> None:
    dispatched: list[str] = []
    monkeypatch.setattr(
        "services.tasks.process_ingestion.delay",
        lambda job_id: dispatched.append(job_id),
    )
    job_id, _shop = _upload_async(client, settings)
    attempts: list[str] = []

    def boom(staged_job_id: str):
        attempts.append(staged_job_id)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("services.ingest.process_ingestion_job", boom)

    # Eager retries recurse through apply(); disable propagate so a Retry
    # result is handled by the eager loop instead of raised to the caller.
    settings.CELERY_TASK_EAGER_PROPAGATES = False
    result = process_ingestion.apply(args=[job_id])

    assert result.get()["status"] == "failed"
    assert attempts == [job_id] * 4  # initial attempt + 3 retries
    job = IngestionJob.objects.get(pk=job_id)
    assert job.status == "failed"
    assert job.error_message == "processing failed: RuntimeError"
    assert job.raw_extracted_json == []
    assert job.pending_input_json is None


def test_worker_retry_succeeds_after_one_transient_failure(
    client, settings, monkeypatch
) -> None:
    monkeypatch.setattr("services.tasks.process_ingestion.delay", lambda job_id: None)
    job_id, _shop = _upload_async(client, settings)
    from services.ingest import process_ingestion_job as real_process

    calls = {"n": 0}

    def flaky(staged_job_id: str):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient blip")
        return real_process(staged_job_id)

    monkeypatch.setattr("services.ingest.process_ingestion_job", flaky)
    settings.CELERY_TASK_EAGER_PROPAGATES = False
    result = process_ingestion.apply(args=[job_id])

    assert result.get()["status"] == "needs_review"
    assert calls["n"] == 2
    job = IngestionJob.objects.get(pk=job_id)
    assert job.status == "needs_review"
    assert job.raw_extracted_json
    assert job.pending_input_json is None


def test_worker_reprocesses_a_job_left_in_processing_after_a_crash(
    client, settings, monkeypatch
) -> None:
    monkeypatch.setattr("services.tasks.process_ingestion.delay", lambda job_id: None)
    job_id, _shop = _upload_async(client, settings)
    IngestionJob.objects.filter(pk=job_id).update(status="processing")

    result = process_ingestion(job_id)

    assert result["status"] == "needs_review"
    assert result["processed"] is True


def test_worker_missing_job_is_a_noop() -> None:
    missing = str(new_uuid())
    assert process_ingestion(missing) == {
        "job_id": missing,
        "status": "missing",
        "processed": False,
    }


@pytest.mark.parametrize(
    ("field", "invalid_number"),
    [
        ("price_npr", float("nan")),
        ("qty", float("inf")),
        ("unit_value", float("-inf")),
    ],
)
def test_upload_non_finite_json_numbers_stage_safely_and_fail_in_worker(
    client, settings, monkeypatch, field, invalid_number
) -> None:
    dispatched: list[str] = []
    monkeypatch.setattr(
        "services.tasks.process_ingestion.delay",
        lambda job_id: dispatched.append(job_id),
    )
    settings.CELERY_TASK_ALWAYS_EAGER = False
    shop = make_shop("Non Finite Shop")
    item = {
        "raw_name": "Rice",
        "normalized_name": "Rice",
        "qty": 1,
        "price_npr": 5.0,
        "unit_value": None,
        "unit_type": "kg",
    }
    item[field] = invalid_number
    # Python json emits the non-standard NaN/Infinity tokens; json.loads accepts them.
    payload = json.dumps([item]).encode()
    assert any(token in payload.decode() for token in ("NaN", "Infinity"))

    response = upload_voice(
        client,
        payload,
        content_type="audio/webm",
        name="note.webm",
        shop_id=str(shop.id),
    )

    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    job = IngestionJob.objects.get(pk=job_id)
    assert job.status == "pending"
    staged = job.pending_input_json
    expected = dict(item)
    expected[field] = "NaN"  # JSON-safe non-finite sentinel
    assert staged == [expected]
    # Stored staging JSON is valid (no non-finite floats) and JSON-safe.
    assert '"NaN"' in json.dumps(staged, allow_nan=False)
    assert all(
        not isinstance(value, float) or math.isfinite(value)
        for entry in staged
        for value in entry.values()
    )

    result = process_ingestion(job_id)

    assert result == {"job_id": job_id, "status": "failed", "processed": True}
    job.refresh_from_db()
    assert job.status == "failed"
    assert job.error_message == "extraction failed: ValueError"
    assert job.raw_extracted_json == []
    assert job.pending_input_json is None
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0


# --- Shop geo sync ----------------------------------------------------------
def test_register_shop_eager_path_syncs_redis_geo_through_outbox(settings, monkeypatch) -> None:
    settings.GEO_BACKEND = "redis"
    fake = FakeGeo()
    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: fake)

    shop = Shop.objects.register(
        name="Geo Event Shop", ward_or_area="Lalitpur", lat=27.67, lng=85.32
    )

    assert fake.added == [
        (str(shop.id), "Geo Event Shop", "Lalitpur", 27.67, 85.32, False)
    ]
    event = OutboxEvent.objects.get()
    assert event.event_type == "shop.registered"
    assert event.aggregate_type == "shop"
    assert event.aggregate_id == shop.id
    assert event.payload == {"shop_id": str(shop.id)}
    assert event.dedupe_key == f"shop.registered:{shop.id}"
    assert event.published_at is not None
    assert event.attempts == 0


def test_register_shop_tolerates_geo_failure_even_when_eager(settings, monkeypatch) -> None:
    settings.GEO_BACKEND = "redis"
    fake = FakeGeo(fail=True)
    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: fake)

    shop = Shop.objects.register(
        name="Still Works", ward_or_area=None, lat=27.671, lng=85.321
    )

    assert Shop.objects.filter(pk=shop.id).exists()
    event = OutboxEvent.objects.get()
    assert event.published_at is not None  # Redis failure is swallowed, not retried


def test_shop_geo_sync_is_async_and_idempotent(settings, monkeypatch) -> None:
    settings.GEO_BACKEND = "redis"
    settings.CELERY_TASK_ALWAYS_EAGER = False
    fake = FakeGeo()
    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: fake)

    shop = Shop.objects.register(
        name="Queued Geo Shop", ward_or_area="Jawalakhel", lat=27.67, lng=85.32
    )
    assert fake.added == []
    event = OutboxEvent.objects.get()
    assert event.published_at is None

    dispatched: list[str] = []
    monkeypatch.setattr(
        "services.tasks.sync_shop_geo.delay", lambda shop_id: dispatched.append(shop_id)
    )
    counts = publish_outbox_batch()
    assert counts == _counts(claimed=1, published=1, retried=0, failed=0)
    assert dispatched == [str(shop.id)]
    assert fake.added == []
    event.refresh_from_db()
    assert event.published_at is not None

    first = sync_shop_geo(str(shop.id))
    second = sync_shop_geo(str(shop.id))
    assert first == {"shop_id": str(shop.id), "indexed": True}
    assert second == {"shop_id": str(shop.id), "indexed": True}
    assert len(fake.added) == 2
    assert fake.added[0] == fake.added[1]


def test_sync_shop_geo_skips_disabled_missing_inactive_and_invalid_ids(
    settings, monkeypatch
) -> None:
    shop = make_shop("Geo Shop")
    inactive = make_shop("Hidden Geo Shop", is_active=False)
    fake = FakeGeo()
    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: fake)

    settings.GEO_BACKEND = "postgres"
    assert sync_shop_geo(str(shop.id)) == {
        "shop_id": str(shop.id),
        "indexed": False,
        "reason": "disabled",
    }

    settings.GEO_BACKEND = "redis"
    missing = str(new_uuid())
    assert sync_shop_geo(missing) == {
        "shop_id": missing,
        "indexed": False,
        "reason": "not_found",
    }
    assert sync_shop_geo("not-a-uuid") == {
        "shop_id": "not-a-uuid",
        "indexed": False,
        "reason": "invalid_id",
    }
    assert sync_shop_geo(str(inactive.id)) == {
        "shop_id": str(inactive.id),
        "indexed": False,
        "reason": "inactive",
    }
    assert fake.added == []


def test_sync_shop_geo_swallows_redis_errors(settings, monkeypatch, caplog) -> None:
    settings.GEO_BACKEND = "redis"
    shop = make_shop("Broken Redis Shop")
    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: FakeGeo(fail=True))
    with caplog.at_level("WARNING", logger="services.tasks"):
        result = sync_shop_geo(str(shop.id))
    assert result == {"shop_id": str(shop.id), "indexed": False, "reason": "error"}
    assert "geo.sync.redis_failed" in caplog.text


# --- Maintenance tasks -------------------------------------------------------
def test_purge_ingest_jobs_task_marks_stuck_processing_and_returns_counts() -> None:
    user = make_user("9800000400")
    old_completed = IngestionJob.objects.create(
        user=user, input_type="voice", status="completed"
    )
    IngestionJob.objects.filter(pk=old_completed.pk).update(
        created_at=timezone.now() - timedelta(days=15)
    )
    stuck = IngestionJob.objects.create(
        user=user, input_type="voice", status="processing"
    )
    IngestionJob.objects.filter(pk=stuck.pk).update(
        created_at=timezone.now() - timedelta(minutes=16)
    )
    fresh = IngestionJob.objects.create(
        user=user, input_type="voice", status="processing"
    )

    counts = purge_ingest_jobs_task()

    assert counts == {
        "marked_failed": 1,
        "deleted_failed": 0,
        "deleted_completed": 1,
        "deleted_needs_review": 0,
    }
    remaining = set(IngestionJob.objects.values_list("pk", flat=True))
    assert remaining == {stuck.pk, fresh.pk}
    stuck.refresh_from_db()
    assert stuck.status == "failed"
    assert stuck.error_message == STUCK_PROCESSING_ERROR_MESSAGE
    fresh.refresh_from_db()
    assert fresh.status == "processing"


# --- Celery configuration sanity --------------------------------------------
def test_celery_routes_queues_beat_and_eager_settings() -> None:
    from config.celery import app

    conf = app.conf
    assert conf.task_always_eager is True
    assert conf.task_eager_propagates is True
    assert conf.broker_url == "memory://"
    assert conf.result_backend in (None, False)
    assert conf.task_ignore_result is True
    assert conf.task_acks_late is True
    assert conf.task_reject_on_worker_lost is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.broker_connection_retry_on_startup is True
    assert conf.task_track_started is True
    assert conf.task_acks_on_failure_or_timeout is True
    assert conf.timezone == "UTC"

    routes = conf.task_routes
    assert routes == {
        "services.tasks.process_ingestion": {"queue": "ingest"},
        "services.tasks.sync_shop_geo": {"queue": "indexing"},
        "services.tasks.purge_ingest_jobs_task": {"queue": "maintenance"},
        "services.tasks.purge_outbox_task": {"queue": "maintenance"},
        "services.tasks.purge_idempotency_task": {"queue": "maintenance"},
    }
    beat = conf.beat_schedule
    assert set(beat) == {
        "purge-ingest-jobs-daily",
        "purge-outbox-daily",
        "purge-idempotency-hourly",
    }
    assert beat["purge-ingest-jobs-daily"]["task"] == "services.tasks.purge_ingest_jobs_task"
    assert beat["purge-outbox-daily"]["task"] == "services.tasks.purge_outbox_task"
    assert beat["purge-idempotency-hourly"]["task"] == "services.tasks.purge_idempotency_task"
    assert beat["purge-idempotency-hourly"]["schedule"].minute == {30}
    assert beat["purge-idempotency-hourly"]["schedule"].hour == set(range(24))
    assert beat["purge-ingest-jobs-daily"]["schedule"].hour == {3}
    assert beat["purge-ingest-jobs-daily"]["schedule"].minute == {0}
    assert beat["purge-outbox-daily"]["schedule"].hour == {3}
    assert beat["purge-outbox-daily"]["schedule"].minute == {15}
    assert beat["purge-ingest-jobs-daily"]["options"] == {"queue": "maintenance"}
    assert beat["purge-outbox-daily"]["options"] == {"queue": "maintenance"}

    # Worker startup imports the service task module (CELERY_IMPORTS / discovery).
    app.loader.import_default_modules()
    for task_name in routes:
        assert task_name in app.tasks
    assert conf.imports == ("services.tasks",)


def test_celery_tasks_are_registered_with_expected_names() -> None:
    from config.celery import app

    app.loader.import_default_modules()
    task = app.tasks["services.tasks.process_ingestion"]
    assert task.max_retries == 3
    assert app.tasks["services.tasks.sync_shop_geo"].name == "services.tasks.sync_shop_geo"
    assert app.tasks["services.tasks.purge_ingest_jobs_task"].name == "services.tasks.purge_ingest_jobs_task"
    assert app.tasks["services.tasks.purge_outbox_task"].name == "services.tasks.purge_outbox_task"
