"""Celery tasks: ingestion worker, shop geo indexing and maintenance beat jobs.

Tasks are thin wrappers over services; they assume at-least-once delivery and
are idempotent. Queues come from ``CELERY_TASK_ROUTES`` in settings: ``ingest``
(ingestion extraction), ``indexing`` (Redis GEO sync), ``maintenance`` (daily
purges). No task reaches the network except the optional Redis GEO client.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from celery import shared_task
from django.conf import settings

logger = logging.getLogger(__name__)

INGEST_MAX_RETRIES = 3
INGEST_RETRY_BACKOFF_CAP_SECONDS = 60


@shared_task(
    bind=True,
    name="services.tasks.process_ingestion",
    max_retries=INGEST_MAX_RETRIES,
)
def process_ingestion(self: Any, job_id: str) -> dict[str, Any]:
    """Async extraction worker for one ingestion job (idempotent, retried)."""
    from services.ingest import fail_ingestion_job, process_ingestion_job

    try:
        result = process_ingestion_job(str(job_id))
    except Exception as exc:
        retries = int(self.request.retries or 0)
        if retries < self.max_retries:
            countdown = min(2 ** (retries + 1), INGEST_RETRY_BACKOFF_CAP_SECONDS)
            logger.warning(
                "ingestion.job.transient_failure job_id=%s attempt=%s/%s "
                "error=%s retry_in=%ss",
                job_id,
                retries + 1,
                self.max_retries,
                type(exc).__name__,
                countdown,
            )
            raise self.retry(exc=exc, countdown=countdown)
        logger.exception(
            "ingestion.job.retries_exhausted job_id=%s retries=%s", job_id, retries
        )
        # Marking failed is itself a DB write; if it fails the exception
        # propagates and the job stays processing for the stuck-job purge.
        return fail_ingestion_job(str(job_id), f"processing failed: {type(exc).__name__}")
    logger.info(
        "ingestion.job.task_done job_id=%s status=%s processed=%s",
        job_id,
        result.get("status"),
        result.get("processed"),
    )
    return result


@shared_task(name="services.tasks.sync_shop_geo")
def sync_shop_geo(shop_id: str) -> dict[str, Any]:
    """Keep the optional Redis GEO read index in sync with one shop.

    No-op unless ``GEO_BACKEND=redis``. Missing/inactive shops are skipped;
    Redis failures are logged and swallowed (the PostgreSQL read path is
    authoritative, matching the previous write-through behaviour). Re-running is
    safe because ``GEOADD``/``HSET`` are idempotent upserts.
    """
    if settings.GEO_BACKEND != "redis":
        return {"shop_id": str(shop_id), "indexed": False, "reason": "disabled"}
    try:
        shop_uuid = uuid.UUID(str(shop_id))
    except (ValueError, TypeError, AttributeError):
        logger.warning("geo.sync.invalid_shop_id shop_id=%r", shop_id)
        return {"shop_id": str(shop_id), "indexed": False, "reason": "invalid_id"}

    from catalog.models import Shop

    shop = Shop.objects.using("default").filter(pk=shop_uuid).first()
    if shop is None:
        logger.warning("geo.sync.shop_missing shop_id=%s", shop_uuid)
        return {"shop_id": str(shop_uuid), "indexed": False, "reason": "not_found"}
    if not shop.is_active:
        return {"shop_id": str(shop_uuid), "indexed": False, "reason": "inactive"}

    try:
        from services.geo import get_shop_geo_index

        get_shop_geo_index().add_shop(
            str(shop.id),
            shop.name,
            shop.ward_or_area,
            shop.lat,
            shop.lng,
            shop.is_verified_merchant,
        )
    except Exception:
        logger.warning(
            "geo.sync.redis_failed shop_id=%s", shop.id, exc_info=True
        )
        return {"shop_id": str(shop.id), "indexed": False, "reason": "error"}
    logger.info("geo.sync.indexed shop_id=%s", shop.id)
    return {"shop_id": str(shop.id), "indexed": True}


@shared_task(name="services.tasks.purge_ingest_jobs_task")
def purge_ingest_jobs_task() -> dict[str, int]:
    """Daily retention for ingestion jobs (defaults from settings/constants)."""
    from services.maintenance import (
        DEFAULT_NEEDS_REVIEW_DAYS,
        DEFAULT_RETENTION_DAYS,
        purge_ingest_jobs,
    )

    counts = purge_ingest_jobs(
        older_than_days=DEFAULT_RETENTION_DAYS,
        needs_review_days=DEFAULT_NEEDS_REVIEW_DAYS,
        stuck_minutes=settings.INGEST_STUCK_MINUTES,
    )
    logger.info("maintenance.purge_ingest_jobs.completed counts=%s", counts)
    return counts


@shared_task(name="services.tasks.purge_idempotency_task")
def purge_idempotency_task() -> int:
    """Hourly cleanup of expired Idempotency-Key records."""
    from services.maintenance import purge_idempotency

    deleted = purge_idempotency()
    logger.info("maintenance.purge_idempotency.completed deleted=%s", deleted)
    return deleted


@shared_task(name="services.tasks.purge_outbox_task")
def purge_outbox_task() -> dict[str, int]:
    """Daily cleanup of published/failed outbox rows past retention windows."""
    from services.maintenance import purge_outbox

    counts = purge_outbox()
    logger.info("maintenance.purge_outbox.completed counts=%s", counts)
    return counts
