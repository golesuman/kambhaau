"""Stripe-style Idempotency-Key records for important write operations.

One row per ``(scope, key)``. The scope is an operation name (``prices.manual``,
``shops.create``, ``ingest.confirm``) rather than a URL path, so the same key
can be reused independently on different operations. The request fingerprint
is a SHA-256 over the operation, HTTP method, request path and canonical
validated body; reusing a key with a different fingerprint is a conflict.

Rows are written in the same transaction as the business writes, so a crash or
exception rolls both back and the caller can retry safely. A committed
``completed`` row replays the stored response without re-running the handler.
"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from catalog.ids import new_uuid
from idempotency.enums import IdempotencyStatus
from idempotency.managers import IdempotencyRecordQuerySet


class IdempotencyRecord(models.Model):
    id = models.UUIDField(primary_key=True, default=new_uuid, editable=False)
    scope = models.CharField(max_length=80)
    key = models.CharField(max_length=255)
    request_hash = models.CharField(max_length=64)
    status = models.CharField(
        max_length=16,
        choices=[(s.value, s.value) for s in IdempotencyStatus],
        default=IdempotencyStatus.IN_PROGRESS.value,
    )
    response_status = models.IntegerField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField()

    objects = IdempotencyRecordQuerySet.as_manager()

    class Meta:
        db_table = "idempotency_records"
        constraints = [
            models.UniqueConstraint(
                fields=["scope", "key"], name="uq_idempotency_scope_key"
            ),
            models.CheckConstraint(
                condition=Q(status__in=[s.value for s in IdempotencyStatus]),
                name="ck_idempotency_status",
            ),
            models.CheckConstraint(
                condition=Q(scope__gt="") & Q(key__gt=""),
                name="ck_idempotency_scope_key_non_empty",
            ),
        ]
        indexes = [
            models.Index(fields=["expires_at"], name="idx_idempotency_expires_at"),
        ]

    def __str__(self) -> str:
        return f"{self.scope}:{self.key}"
