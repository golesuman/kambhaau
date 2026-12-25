"""DRF mixin implementing the optional ``Idempotency-Key`` header.

The header is only honoured on ``POST``; other methods take the normal DRF
path (so e.g. ``PUT`` with a bad body and a key returns 405, not 422).

Flow for a protected POST endpoint when the header is present:

1. ``initial()`` runs first (authentication/permissions such as ``RequireAdmin``),
   so unauthorized or misconfigured requests never create a record.
2. The view's ``idempotency_payload(request)`` validates the body; validation
   errors raise before any record is written, so the caller can retry with the
   corrected payload under the same key.
3. A SHA-256 fingerprint covers method, operation scope, request path (so
   ``/ingest/jobs/{job_id}/confirm`` is bound to its job) and canonical JSON of
   the validated body.
4. In one transaction on the write DB: claim ``(scope, key)``; replay a completed
   row (header ``Idempotency-Replayed: true``, handler not executed); raise 409
   for a different fingerprint or a fresh in-progress lease; otherwise run the
   handler, store a 2xx response and complete the row. Eager outbox dispatch
   requested by the handler (e.g. shop GEO sync) is deferred via
   ``defer_outbox_dispatch`` until this atomic block commits and is dropped on
   rollback.

If the handler raises (validation/not-found/etc.) or returns a non-2xx
response, the transaction rolls back, including the idempotency row, so the
same key can be retried once the request is corrected. Only 2xx responses are
stored and replayed. Requests without the header keep the existing behaviour.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, router, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.utils.encoders import JSONEncoder
from rest_framework.views import APIView

from idempotency.enums import IdempotencyClaimOutcome, IdempotencyScope
from idempotency.exceptions import IdempotencyConflict, IdempotencyInProgress
from idempotency.models import IdempotencyRecord
from outbox.relay import defer_outbox_dispatch

IDEMPOTENCY_HEADER = "Idempotency-Key"
REPLAY_HEADER = "Idempotency-Replayed"
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,255}$")


def validate_idempotency_key(raw_key: str | None) -> str:
    """Return a valid key or raise a 422 ``validation_failed`` for the header."""
    if not isinstance(raw_key, str) or not _KEY_RE.fullmatch(raw_key):
        raise DRFValidationError(
            {
                IDEMPOTENCY_HEADER: (
                    "Idempotency-Key must be 1-255 characters using "
                    "A-Z a-z 0-9 . _ : -"
                )
            }
        )
    return raw_key


def request_fingerprint(
    *, method: str, scope: str, path: str, payload: Any
) -> str:
    """SHA-256 over the canonical request (validated body included)."""
    canonical = json.dumps(
        {
            "method": method.upper(),
            "scope": scope,
            "path": path,
            "body": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def idempotent_scope(view: APIView) -> str:
    scope = getattr(view, "idempotency_scope", "")
    if not scope:
        raise RuntimeError(
            f"{view.__class__.__name__} uses IdempotentWriteMixin without "
            "idempotency_scope"
        )
    if isinstance(scope, IdempotencyScope):
        return scope.value
    return str(scope)


def _json_safe(data: Any) -> Any:
    """Normalise a Response body to plain JSON types for storage/replay."""
    return json.loads(json.dumps(data, cls=JSONEncoder))


class IdempotentWriteMixin:
    """Adds optional ``Idempotency-Key`` replay to an ``APIView``.

    Protected views set ``idempotency_scope`` and implement
    ``idempotency_payload(request) -> Any`` returning the serializer-validated
    request data used for the fingerprint (and later validated again by the
    handler).
    """

    idempotency_scope: IdempotencyScope | str = ""

    def idempotency_payload(self, request: Request) -> Any:  # pragma: no cover
        raise NotImplementedError

    def dispatch(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        """DRF's dispatch with the idempotent wrapper around the method handler."""
        self.args = args
        self.kwargs = kwargs
        request = self.initialize_request(request, *args, **kwargs)
        self.request = request
        self.headers = self.default_response_headers  # type: ignore[assignment]
        try:
            # Permissions/auth run before any idempotency record is touched.
            self.initial(request, *args, **kwargs)
            if request.method.lower() in self.http_method_names:
                handler = getattr(
                    self, request.method.lower(), self.http_method_not_allowed
                )
            else:
                handler = self.http_method_not_allowed
            if request.method != "POST" or IDEMPOTENCY_HEADER not in request.headers:
                response = handler(request, *args, **kwargs)
            else:
                response = self._dispatch_idempotent(request, handler, *args, **kwargs)
        except Exception as exc:
            response = self.handle_exception(exc)
        self.response = self.finalize_response(request, response, *args, **kwargs)
        return self.response

    def _dispatch_idempotent(
        self, request: Request, handler: Any, *args: Any, **kwargs: Any
    ) -> Response:
        key = validate_idempotency_key(request.headers.get(IDEMPOTENCY_HEADER))
        scope = idempotent_scope(self)
        payload = self.idempotency_payload(request)
        request_hash = request_fingerprint(
            method=request.method, scope=scope, path=request.path, payload=payload
        )
        write_db = router.db_for_write(IdempotencyRecord) or DEFAULT_DB_ALIAS
        now = timezone.now()
        ttl = timedelta(hours=settings.IDEMPOTENCY_TTL_HOURS)
        lock_timeout = timedelta(seconds=settings.IDEMPOTENCY_LOCK_TIMEOUT_SECONDS)

        # Hold eager relay dispatches (Shop.register etc.) until this outer
        # transaction has committed; a rolled-back request never reaches Redis.
        with defer_outbox_dispatch() as deferred_dispatch, transaction.atomic(
            using=write_db
        ):
            claim = IdempotencyRecord.objects.claim(
                scope=scope,
                key=key,
                request_hash=request_hash,
                ttl=ttl,
                lock_timeout=lock_timeout,
                now=now,
            )
            if claim.outcome is IdempotencyClaimOutcome.CONFLICT:
                raise IdempotencyConflict()
            if claim.outcome is IdempotencyClaimOutcome.IN_PROGRESS:
                raise IdempotencyInProgress()
            if claim.outcome is IdempotencyClaimOutcome.REPLAY:
                stored = claim.record.response_body
                if isinstance(stored, dict) and set(stored) == {
                    "success",
                    "data",
                    "error",
                    "meta",
                }:
                    # Rebuild the top-level envelope in canonical key order
                    # (JSONB does not preserve key order on PostgreSQL).
                    stored = {
                        "success": stored["success"],
                        "data": stored["data"],
                        "error": stored["error"],
                        "meta": stored["meta"],
                    }
                response = Response(stored, status=claim.record.response_status)
                response[REPLAY_HEADER] = "true"
                return response

            response = handler(request, *args, **kwargs)
            if not 200 <= response.status_code < 300:
                # Only 2xx outcomes are stored; roll back claim with the request.
                deferred_dispatch.cancel()
                transaction.set_rollback(True, using=write_db)
                return response
            completed = IdempotencyRecord.objects.complete(
                claim.record.pk,
                response_status=response.status_code,
                response_body=_json_safe(response.data),
                now=timezone.now(),
            )
            if completed != 1:
                raise RuntimeError(
                    f"idempotency record {claim.record.pk} was not completed "
                    f"(updated {completed} rows); rolling back"
                )
        return response
