"""Custom QuerySet for transactional-outbox data access (no repository layer).

Claiming is multi-relay safe: on PostgreSQL due rows are locked with
``SELECT ... FOR UPDATE SKIP LOCKED`` inside a short transaction and marked by
``claimed_at``; on backends without row locks (SQLite tests/local) each
candidate is claimed with a guarded ``UPDATE ... WHERE still claimable`` and the
row count decides ownership. A relay that crashes after claiming leaves the row
unpublished; once the claim timeout passes another relay may claim it again
(at-least-once delivery).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, Iterable

from django.db import (
    DEFAULT_DB_ALIAS,
    IntegrityError,
    connections,
    models,
    router,
    transaction,
)
from django.db.models import Q
from django.utils import timezone

from outbox.enums import (
    AttemptResult,
    OutboxAggregateType,
    OutboxAttemptOutcome,
    OutboxEventType,
)

MAX_ERROR_LENGTH = 1000


def _enum_value(value: Any) -> Any:
    return value.value if hasattr(value, "value") else str(value)


def _as_uuid(value: str | uuid.UUID) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


class OutboxEventQuerySet(models.QuerySet):
    def _write_db(self) -> str:
        return router.db_for_write(self.model) or DEFAULT_DB_ALIAS

    # --- Producer side ------------------------------------------------------
    def enqueue(
        self,
        event_type: OutboxEventType | str,
        aggregate_type: OutboxAggregateType | str,
        aggregate_id: str | uuid.UUID,
        payload: dict[str, Any] | None = None,
        *,
        dedupe_key: str | None = None,
        available_at: datetime | None = None,
    ) -> Any:
        """Insert an event (idempotent on ``dedupe_key`` when supplied).

        Returns the existing row when an event with the same ``dedupe_key`` is
        already present (created earlier or concurrently). NULL ``dedupe_key``
        always inserts a new row.
        """
        alias = self._write_db()
        values: dict[str, Any] = {
            "event_type": _enum_value(event_type),
            "aggregate_type": _enum_value(aggregate_type),
            "aggregate_id": _as_uuid(aggregate_id),
            "payload": payload if payload is not None else {},
            "available_at": available_at or timezone.now(),
        }
        if dedupe_key is None:
            return self.using(alias).create(**values)
        values["dedupe_key"] = dedupe_key
        last_error: IntegrityError | None = None
        for _attempt in range(3):
            try:
                # Nested savepoint: a unique violation from a concurrent
                # producer (or an already-present key) rolls back only this
                # insert, leaving the caller's transaction usable.
                with transaction.atomic(using=alias):
                    return self.using(alias).create(**values)
            except IntegrityError as exc:
                last_error = exc
            existing = self.using(alias).filter(dedupe_key=dedupe_key).first()
            if existing is not None:
                return existing
        if last_error is not None:
            raise last_error
        return self.using(alias).get(dedupe_key=dedupe_key)

    # --- Relay side ---------------------------------------------------------
    def pending(self) -> "OutboxEventQuerySet":
        return self.filter(published_at__isnull=True, failed_at__isnull=True)

    def due(self, now: datetime) -> "OutboxEventQuerySet":
        return self.pending().filter(available_at__lte=now)

    def claimable(self, now: datetime, claim_timeout: timedelta) -> "OutboxEventQuerySet":
        """Due rows never claimed, or claimed at/before ``now - claim_timeout``."""
        cutoff = now - claim_timeout
        return self.due(now).filter(Q(claimed_at__isnull=True) | Q(claimed_at__lte=cutoff))

    def claim_batch(
        self, limit: int, now: datetime, claim_timeout: timedelta
    ) -> list[Any]:
        """Claim up to ``limit`` due rows, setting ``claimed_at=now``.

        Ordered by ``(available_at, created_at, id)``. Returns only rows this
        call actually claimed. On PostgreSQL ``SKIP LOCKED`` lets concurrent
        relays claim disjoint rows without waiting; on SQLite the guarded
        per-row UPDATE does the same job.
        """
        limit = int(limit)
        if limit <= 0:
            return []
        alias = self._write_db()
        base = (
            self.using(alias)
            .claimable(now, claim_timeout)
            .order_by("available_at", "created_at", "id")
        )
        claimed_rows: list[Any] = []
        with transaction.atomic(using=alias):
            if connections[alias].features.has_select_for_update:
                rows = list(base.select_for_update(skip_locked=True)[:limit])
                if not rows:
                    return []
                ids = [row.pk for row in rows]
                self.using(alias).filter(pk__in=ids).update(claimed_at=now)
                for row in rows:
                    row.claimed_at = now
                return rows
            for row in list(base[:limit]):
                updated = (
                    self.using(alias)
                    .claimable(now, claim_timeout)
                    .filter(pk=row.pk)
                    .update(claimed_at=now)
                )
                if updated == 1:
                    row.claimed_at = now
                    claimed_rows.append(row)
        return claimed_rows

    def mark_published(
        self, ids: Iterable[str | uuid.UUID], now: datetime | None = None
    ) -> int:
        """Mark still-pending rows published (clears the claim lease)."""
        wanted = [_as_uuid(value) for value in ids]
        if not wanted:
            return 0
        published_at = now or timezone.now()
        return (
            self.using(self._write_db())
            .pending()
            .filter(pk__in=wanted)
            .update(published_at=published_at, claimed_at=None)
        )

    def mark_attempt_failed(
        self,
        event_id: str | uuid.UUID,
        *,
        error: str,
        backoff_seconds: float,
        max_attempts: int,
        now: datetime | None = None,
    ) -> AttemptResult | None:
        """Record a failed dispatch: increment attempts, backoff or dead-letter.

        Returns an :class:`AttemptResult` (outcome ``RETRIED`` or ``FAILED`` with
        the new attempt count and timestamps), or ``None`` when the row was
        already terminal or concurrently changed (nothing written).
        """
        alias = self._write_db()
        failed_at_time = now or timezone.now()
        event = (
            self.using(alias)
            .filter(pk=_as_uuid(event_id), published_at__isnull=True, failed_at__isnull=True)
            .first()
        )
        if event is None:
            return None
        attempts = event.attempts + 1
        updates: dict[str, Any] = {
            "attempts": attempts,
            "last_error": str(error)[:MAX_ERROR_LENGTH],
            "claimed_at": None,
        }
        if attempts >= max_attempts:
            updates["failed_at"] = failed_at_time
            outcome = OutboxAttemptOutcome.FAILED
            available_at = event.available_at
            failed_at = failed_at_time
        else:
            available_at = failed_at_time + timedelta(
                seconds=max(0.0, float(backoff_seconds))
            )
            updates["available_at"] = available_at
            outcome = OutboxAttemptOutcome.RETRIED
            failed_at = None
        updated = (
            self.using(alias)
            .pending()
            .filter(pk=event.pk, attempts=event.attempts)
            .update(**updates)
        )
        if updated != 1:
            return None
        return AttemptResult(
            outcome=outcome,
            attempts=attempts,
            available_at=available_at,
            failed_at=failed_at,
        )

    # --- Retention ----------------------------------------------------------
    def purge_expired(
        self, *, published_before: datetime, failed_before: datetime
    ) -> dict[str, int]:
        """Delete published/failed rows past their terminal-timestamp cutoffs.

        Published rows are aged by ``published_at``; dead-lettered rows by
        ``failed_at``. Pending rows (never published, never dead-lettered) and
        rows in retry backoff are never deleted here.
        """
        alias = self._write_db()
        published = self.using(alias).filter(
            published_at__isnull=False, published_at__lt=published_before
        )
        deleted_published = published.count()
        published.delete()
        failed = self.using(alias).filter(
            failed_at__isnull=False, failed_at__lt=failed_before
        )
        deleted_failed = failed.count()
        failed.delete()
        return {"deleted_published": deleted_published, "deleted_failed": deleted_failed}
