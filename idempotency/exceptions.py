"""409 errors for Idempotency-Key conflicts (code overrides the status default)."""

from __future__ import annotations

from rest_framework import exceptions, status


class IdempotencyConflict(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "Idempotency-Key was reused with a different request payload"
    default_code = "idempotency_conflict"
    error_code = "idempotency_conflict"


class IdempotencyInProgress(exceptions.APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "A request with this Idempotency-Key is still in progress"
    default_code = "idempotency_in_progress"
    error_code = "idempotency_in_progress"
