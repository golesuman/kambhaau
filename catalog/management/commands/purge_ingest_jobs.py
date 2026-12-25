"""Retention command for ingestion jobs.

Pass (on the primary, ``using("default")``):

1. Stale ``pending``/``processing`` jobs older than ``--older-than-days``
   (default 14) are marked ``failed`` with an explanatory error message.
2. Terminal (``failed``/``completed``) jobs older than the cutoff are deleted.
   Completed jobs' committed prices already live in ``shop_prices`` /
   ``price_history``, so deleting the job rows is safe. Because step 1 runs
   first, stale active jobs are marked failed and then removed by the same
   deletion pass.

The command is idempotent: after one run no job older than the cutoff remains,
so an immediate re-run writes nothing and reports zeros.
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from catalog.models import IngestionJob

DEFAULT_RETENTION_DAYS = 14
STALE_ERROR_MESSAGE = "expired before completion (stale pending/processing job)"


class Command(BaseCommand):
    help = (
        "Mark stale pending/processing ingestion jobs as failed and delete "
        "failed/completed jobs older than N days (default 14). Intended for a "
        "daily cron/timer; idempotent."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--older-than-days",
            type=int,
            default=DEFAULT_RETENTION_DAYS,
            help=(
                "Retention window in days (default 14). Jobs created before "
                "now - N days are marked failed (if pending/processing) and "
                "removed (if failed/completed)."
            ),
        )

    def handle(self, *args: object, **options: object) -> None:
        days = int(options["older_than_days"])
        if days < 1:
            raise CommandError("--older-than-days must be >= 1")
        cutoff = timezone.now() - timedelta(days=days)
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

        self.stdout.write(
            f"Purge complete (older than {days} days): "
            f"marked_failed={marked_failed} deleted_failed={deleted_failed} "
            f"deleted_completed={deleted_completed}"
        )
