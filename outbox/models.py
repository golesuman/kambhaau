"""Transactional outbox rows (shared by every producer and the relay).

Producers write an :class:`OutboxEvent` in the same database transaction as the
domain change. The relay (management command ``publish_outbox`` / compose
``relay`` service, or the eager post-transaction pass in local/test) claims due
rows, dispatches the mapped Celery task outside any transaction, and only then
marks the row published. Failed dispatches retry with exponential backoff until
``OUTBOX_MAX_ATTEMPTS`` dead-letters the row (``failed_at``).
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.utils import timezone

from catalog.ids import new_uuid
from outbox.managers import OutboxEventQuerySet


class OutboxEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=new_uuid, editable=False)
    event_type = models.CharField(max_length=100, db_index=True)
    aggregate_type = models.CharField(max_length=100)
    aggregate_id = models.UUIDField()
    payload = models.JSONField(default=dict, blank=True)
    # Optional idempotency key for producers: unique when set, NULL otherwise.
    dedupe_key = models.CharField(max_length=200, null=True, blank=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Earliest time the relay may claim the row (retry backoff moves it forward).
    available_at = models.DateTimeField(default=timezone.now)
    published_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    attempts = models.IntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    # Claim lease held by a relay while dispatching; expires after the claim timeout.
    claimed_at = models.DateTimeField(null=True, blank=True)

    objects = OutboxEventQuerySet.as_manager()

    class Meta:
        db_table = "outbox_events"
        constraints = [
            models.CheckConstraint(
                condition=Q(attempts__gte=0), name="ck_outbox_attempts_non_negative"
            ),
        ]
        indexes = [
            # Relay claim query: pending and due rows in (available_at, created_at) order.
            models.Index(
                fields=["available_at", "created_at"],
                name="idx_outbox_pending_due",
                condition=Q(published_at__isnull=True, failed_at__isnull=True),
            ),
            # Row age / audit lookup (retention filters terminal timestamps).
            models.Index(fields=["created_at"], name="idx_outbox_created_at"),
        ]

    def __str__(self) -> str:
        return f"{self.event_type}:{self.id}"
