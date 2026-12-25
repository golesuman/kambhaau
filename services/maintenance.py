"""Retention/maintenance use cases shared by management commands and beat tasks.

Exact retention rules for ingestion jobs (all on the primary alias):

1. ``pending`` jobs created more than ``older_than_days`` ago are marked
   ``failed`` with an explanatory error message.
2. ``processing`` jobs created more than ``stuck_minutes`` ago (or more than
   ``older_than_days`` ago, whichever is sooner) are marked ``failed``: a
   worker should finish deterministic extraction in seconds, so a long-lived
   ``processing`` row means the worker died and no redelivery arrived.
3. ``failed``/``completed`` jobs created more than ``older_than_days`` ago are
   deleted (including any active jobs just marked failed in step 1/2 that are
   already past that window). Completed jobs' committed prices already live in
   ``shop_prices`` / ``price_history``, so deleting the job rows is safe.
4. ``needs_review`` jobs created more than ``needs_review_days`` ago are
   deleted (unconfirmed extraction results nobody acted on).

Re-running immediately reports zeros and writes nothing.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone

DEFAULT_RETENTION_DAYS = 14
DEFAULT_NEEDS_REVIEW_DAYS = 30
STALE_PENDING_ERROR_MESSAGE = "expired before completion (stale pending job)"
STUCK_PROCESSING_ERROR_MESSAGE = (
    "worker did not finish processing within the stuck-job window"
)


def purge_ingest_jobs(
    *,
    older_than_days: int,
    needs_review_days: int,
    stuck_minutes: int,
    now: datetime | None = None,
) -> dict[str, int]:
    """Apply the ingestion-job retention rules and return the counts."""
    from catalog.models import IngestionJob
    from services.job_store import JobStatus

    current = now or timezone.now()
    cutoff = current - timedelta(days=older_than_days)
    needs_review_cutoff = current - timedelta(days=needs_review_days)
    stuck_cutoff = current - timedelta(minutes=stuck_minutes)
    # processing is stale on the sooner of the two windows.
    processing_cutoff = max(cutoff, stuck_cutoff)

    jobs = IngestionJob.objects.using("default")
    marked_pending = jobs.filter(
        status=JobStatus.pending.value, created_at__lt=cutoff
    ).update(
        status=JobStatus.failed.value, error_message=STALE_PENDING_ERROR_MESSAGE
    )
    marked_processing = jobs.filter(
        status=JobStatus.processing.value, created_at__lt=processing_cutoff
    ).update(
        status=JobStatus.failed.value,
        error_message=STUCK_PROCESSING_ERROR_MESSAGE,
    )
    marked_failed = marked_pending + marked_processing

    failed_jobs = jobs.filter(status=JobStatus.failed.value, created_at__lt=cutoff)
    deleted_failed = failed_jobs.count()
    failed_jobs.delete()

    completed_jobs = jobs.filter(
        status=JobStatus.completed.value, created_at__lt=cutoff
    )
    deleted_completed = completed_jobs.count()
    completed_jobs.delete()

    needs_review_jobs = jobs.filter(
        status=JobStatus.needs_review.value, created_at__lt=needs_review_cutoff
    )
    deleted_needs_review = needs_review_jobs.count()
    needs_review_jobs.delete()

    return {
        "marked_failed": marked_failed,
        "deleted_failed": deleted_failed,
        "deleted_completed": deleted_completed,
        "deleted_needs_review": deleted_needs_review,
    }


def format_purge_counts(
    counts: dict[str, int], *, older_than_days: int, needs_review_days: int
) -> str:
    return (
        f"Purge complete (older than {older_than_days} days; needs_review older "
        f"than {needs_review_days} days): marked_failed={counts['marked_failed']} "
        f"deleted_failed={counts['deleted_failed']} "
        f"deleted_completed={counts['deleted_completed']} "
        f"deleted_needs_review={counts['deleted_needs_review']}"
    )


def purge_idempotency(*, now: datetime | None = None) -> int:
    """Delete expired Idempotency-Key records; returns the deleted count."""
    from idempotency.models import IdempotencyRecord

    return IdempotencyRecord.objects.purge_expired(now=now or timezone.now())


def purge_outbox(*, now: datetime | None = None) -> dict[str, int]:
    """Delete outbox rows past retention (published_at / failed_at cutoffs)."""
    from django.conf import settings

    from outbox.models import OutboxEvent

    current = now or timezone.now()
    return OutboxEvent.objects.purge_expired(
        published_before=current - timedelta(days=settings.OUTBOX_RETENTION_DAYS),
        failed_before=current - timedelta(days=settings.OUTBOX_FAILED_RETENTION_DAYS),
    )

