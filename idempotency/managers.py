"""Custom QuerySet for Idempotency-Key state (no repository layer).

``claim`` performs the atomic get-or-create used by the view mixin and returns
a :class:`ClaimResult` carrying an :class:`IdempotencyClaimOutcome`:

- no row → insert ``IN_PROGRESS`` → ``CLAIMED``
- completed row with same hash → ``REPLAY``
- different request hash → ``CONFLICT``
- fresh ``IN_PROGRESS`` row → ``IN_PROGRESS``
- stale ``IN_PROGRESS`` row (lease expired) with same hash → guarded takeover →
  ``CLAIMED``
- expired row (``expires_at <= now``) → treated as absent and replaced →
  ``CLAIMED``

The insert runs in a nested savepoint so an ``IntegrityError`` from the unique
``(scope, key)`` constraint does not poison the caller's transaction. State
changes on existing rows are guarded updates on the previously read values, so
two racing requests cannot both take over a stale lease.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from django.db import DEFAULT_DB_ALIAS, IntegrityError, models, router, transaction
from django.utils import timezone

from idempotency.enums import (
    ClaimResult,
    IdempotencyClaimOutcome,
    IdempotencyStatus,
)


def _as_uuid(value: str | uuid.UUID) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


class IdempotencyRecordQuerySet(models.QuerySet):
    def _write_db(self) -> str:
        return router.db_for_write(self.model) or DEFAULT_DB_ALIAS

    def claim(
        self,
        *,
        scope: str,
        key: str,
        request_hash: str,
        ttl: timedelta,
        lock_timeout: timedelta,
        now: datetime | None = None,
    ) -> ClaimResult:
        """Atomically claim ``(scope, key)`` and return a :class:`ClaimResult`."""
        alias = self._write_db()
        current = now or timezone.now()
        expires_at = current + ttl
        last_error: IntegrityError | None = None
        for _attempt in range(3):
            try:
                with transaction.atomic(using=alias):
                    record = self.using(alias).create(
                        scope=scope,
                        key=key,
                        request_hash=request_hash,
                        status=IdempotencyStatus.IN_PROGRESS.value,
                        expires_at=expires_at,
                    )
                return ClaimResult(record=record, outcome=IdempotencyClaimOutcome.CLAIMED)
            except IntegrityError as exc:
                # Another row already holds (scope, key); inspect it below. The
                # nested savepoint keeps the outer transaction usable on PostgreSQL.
                last_error = exc

            record = self.using(alias).filter(scope=scope, key=key).first()
            if record is None:
                continue  # concurrently purged; try inserting again

            if record.expires_at <= current:
                # Expired rows are treated as absent: replace in place (guarded).
                replaced = (
                    self.using(alias)
                    .filter(pk=record.pk, expires_at__lte=current)
                    .update(
                        request_hash=request_hash,
                        status=IdempotencyStatus.IN_PROGRESS.value,
                        response_status=None,
                        response_body=None,
                        created_at=current,
                        updated_at=current,
                        expires_at=expires_at,
                    )
                )
                if replaced == 1:
                    record.refresh_from_db(using=alias)
                    return ClaimResult(
                        record=record, outcome=IdempotencyClaimOutcome.CLAIMED
                    )
                continue

            if record.request_hash != request_hash:
                return ClaimResult(
                    record=record, outcome=IdempotencyClaimOutcome.CONFLICT
                )
            if record.status == IdempotencyStatus.COMPLETED.value:
                return ClaimResult(record=record, outcome=IdempotencyClaimOutcome.REPLAY)
            if record.updated_at <= current - lock_timeout:
                # Stale in-progress lease: takeover is allowed for the same
                # fingerprint only, guarded by the previous updated_at value.
                takeover = (
                    self.using(alias)
                    .filter(
                        pk=record.pk,
                        status=IdempotencyStatus.IN_PROGRESS.value,
                        request_hash=request_hash,
                        updated_at=record.updated_at,
                    )
                    .update(updated_at=current, expires_at=expires_at)
                )
                if takeover == 1:
                    record.updated_at = current
                    record.expires_at = expires_at
                    return ClaimResult(
                        record=record, outcome=IdempotencyClaimOutcome.CLAIMED
                    )
                # Lost the takeover race; re-read and classify once more.
                record = self.using(alias).filter(pk=record.pk).first()
                if record is None:
                    continue
                if record.request_hash != request_hash:
                    return ClaimResult(
                        record=record, outcome=IdempotencyClaimOutcome.CONFLICT
                    )
                if record.status == IdempotencyStatus.COMPLETED.value:
                    return ClaimResult(
                        record=record, outcome=IdempotencyClaimOutcome.REPLAY
                    )
            return ClaimResult(record=record, outcome=IdempotencyClaimOutcome.IN_PROGRESS)
        if last_error is not None:
            raise last_error
        raise RuntimeError("could not claim idempotency record")

    def complete(
        self,
        record_id: str | uuid.UUID,
        *,
        response_status: int,
        response_body: Any,
        now: datetime | None = None,
    ) -> int:
        """Mark an ``in_progress`` row completed with its stored response."""
        completed_at = now or timezone.now()
        return (
            self.using(self._write_db())
            .filter(pk=_as_uuid(record_id), status=IdempotencyStatus.IN_PROGRESS.value)
            .update(
                status=IdempotencyStatus.COMPLETED.value,
                response_status=response_status,
                response_body=response_body,
                updated_at=completed_at,
            )
        )

    def purge_expired(self, now: datetime | None = None) -> int:
        """Delete rows whose TTL has elapsed and return the deleted count."""
        current = now or timezone.now()
        expired = self.using(self._write_db()).filter(expires_at__lte=current)
        deleted = expired.count()
        expired.delete()
        return deleted
