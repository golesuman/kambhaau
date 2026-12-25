"""Retention command for ingestion jobs (primary database only).

Thin CLI wrapper over ``services.maintenance.purge_ingest_jobs`` (also run by
the ``purge_ingest_jobs_task`` Celery beat task). Rules, each using
``created_at`` compared with ``now - window``:

1. ``pending`` jobs older than ``--older-than-days`` (default 14) are marked
   ``failed``.
2. ``processing`` jobs older than ``--stuck-minutes`` (default
   ``settings.INGEST_STUCK_MINUTES`` = 15) or ``--older-than-days`` are marked
   ``failed`` (a worker that never finishes leaves a stuck row).
3. ``failed``/``completed`` jobs older than ``--older-than-days`` are deleted.
4. ``needs_review`` jobs older than ``--needs-review-days`` (default 30) are
   deleted.

Completed jobs' committed prices live in ``shop_prices``/``price_history``, so
deleting the job rows is safe. A single run removes every job past its window;
re-running immediately reports zeros and writes nothing.
"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from services.maintenance import (
    DEFAULT_NEEDS_REVIEW_DAYS,
    DEFAULT_RETENTION_DAYS,
    format_purge_counts,
    purge_ingest_jobs,
)


class Command(BaseCommand):
    help = (
        "Mark stale pending/processing ingestion jobs failed, delete "
        "failed/completed jobs older than --older-than-days (default 14), and "
        "delete needs_review jobs older than --needs-review-days (default 30). "
        "Processing jobs stuck for --stuck-minutes (default INGEST_STUCK_MINUTES) "
        "are also marked failed. Committed prices/history are kept."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--older-than-days",
            type=int,
            default=DEFAULT_RETENTION_DAYS,
            help=(
                "Retention window in days for pending/failed/completed jobs "
                "(default 14)."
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
        parser.add_argument(
            "--stuck-minutes",
            type=int,
            default=None,
            help=(
                "Mark processing jobs older than this many minutes failed "
                f"(default settings.INGEST_STUCK_MINUTES="
                f"{settings.INGEST_STUCK_MINUTES}). Must be >= 1."
            ),
        )

    def handle(self, *args: object, **options: object) -> None:
        days = int(options["older_than_days"])
        needs_review_days = int(options["needs_review_days"])
        stuck_minutes = (
            int(settings.INGEST_STUCK_MINUTES)
            if options["stuck_minutes"] is None
            else int(options["stuck_minutes"])
        )
        if days < 1:
            raise CommandError("--older-than-days must be >= 1")
        if needs_review_days < 1:
            raise CommandError("--needs-review-days must be >= 1")
        if stuck_minutes < 1:
            raise CommandError("--stuck-minutes must be >= 1")

        counts = purge_ingest_jobs(
            older_than_days=days,
            needs_review_days=needs_review_days,
            stuck_minutes=stuck_minutes,
        )
        self.stdout.write(
            format_purge_counts(
                counts, older_than_days=days, needs_review_days=needs_review_days
            )
        )
