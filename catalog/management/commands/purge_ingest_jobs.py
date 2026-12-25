"""Retention command for ingestion jobs (primary database only).

Exact rules (each uses ``created_at`` compared with ``now - days``):

1. ``pending``/``processing`` jobs older than ``--older-than-days`` (default 14)
   are marked ``failed`` with an explanatory error message.
2. ``failed`` jobs older than ``--older-than-days`` are deleted, which includes
   any stale active jobs just marked failed in step 1.
3. ``completed`` jobs older than ``--older-than-days`` are deleted. Their
   committed prices already live in ``shop_prices`` / ``price_history``, so
   deleting the job rows is safe.
4. ``needs_review`` jobs older than ``--needs-review-days`` (default 30) are
   deleted (unconfirmed extraction results that were never acted on).

A single run therefore removes every job past its retention window: after it,
no ``failed``/``completed`` job older than ``older-than-days`` and no
``needs_review`` job older than ``needs-review-days`` remains (aged
``pending``/``processing`` jobs are first marked failed and then deleted by the
same failed-job pass). Re-running immediately after reports zeros and writes
nothing.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from catalog.models import IngestionJob

DEFAULT_RETENTION_DAYS = 14
DEFAULT_NEEDS_REVIEW_DAYS = 30
STALE_ERROR_MESSAGE = "expired before completion (stale pending/processing job)"


class Command(BaseCommand):
    help = (
        "Mark stale pending/processing ingestion jobs failed, delete "
        "failed/completed jobs older than --older-than-days (default 14), and "
        "delete needs_review jobs older than --needs-review-days (default 30). "
        "Prices/history of completed jobs are kept. Intended for daily cron."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--older-than-days",
            type=int,
            default=DEFAULT_RETENTION_DAYS,
            help=(
                "Retention window in days for failed/completed jobs and for "
                "marking stale pending/processing jobs failed (default 14)."
            ),
        )
        parser.add_argument(
            "--needs-review-days",
            type=int,
            default=DEFAULT_NEEDS_REVIEW_DAYS,
            help=(
                "Delete needs_review jobs created more than this many days ago "
                "(default 30). Must be >= 1."
            ),
        )

    def handle(self, *args: object, **options: object) -> None:
        days = int(options["older_than_days"])
        needs_review_days = int(options["needs_review_days"])
        if days < 1:
            raise CommandError("--older-than-days must be >= 1")
        if needs_review_days < 1:
            raise CommandError("--needs-review-days must be >= 1")

        now = timezone.now()
        cutoff = now - timedelta(days=days)
        needs_review_cutoff = now - timedelta(days=needs_review_days)
        jobs = IngestionJob.objects.using("default")

        marked_failed = jobs.filter(
            status__in=["pending", "processing"], created_at__lt=cutoff
        ).update(status="failed", error_message=STALE_ERROR_MESSAGE)

        failed_jobs = jobs.filter(status="failed", created_at__lt=cutoff)
        deleted_failed = failed_jobs.count()
        failed_jobs.delete()

        completed_jobs = jobs.filter(status="completed", created_at__lt=cutoff)
        deleted_completed = completed_jobs.count()
        completed_jobs.delete()

        needs_review_jobs = jobs.filter(
            status="needs_review", created_at__lt=needs_review_cutoff
        )
        deleted_needs_review = needs_review_jobs.count()
        needs_review_jobs.delete()

        self.stdout.write(
            f"Purge complete (older than {days} days; needs_review older than "
            f"{needs_review_days} days): marked_failed={marked_failed} "
            f"deleted_failed={deleted_failed} "
            f"deleted_completed={deleted_completed} "
            f"deleted_needs_review={deleted_needs_review}"
        )
