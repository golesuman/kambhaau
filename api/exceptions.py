"""Uniform API envelope for every error, including DRF validation errors.

Envelope::

    {"success": false, "data": null,
     "error": {"code": "...", "message": "...", "details": [{"field", "reason"}]},
     "meta": {}}

HTTP status codes and the ``error`` code/message/details values keep the
original contract. DRF raises ``ValidationError`` with HTTP 400, so the handler
maps it to 422 and the original code table.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from django.core.exceptions import RequestDataTooBig
from django.db import IntegrityError
from django.http import JsonResponse
from rest_framework import exceptions as drf_exceptions
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from api.responses import error_payload

_HTTP_ERROR_CODES = {
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_failed",
    503: "service_unavailable",
}


def error_code_for_status(status_code: int) -> str:
    return _HTTP_ERROR_CODES.get(status_code, "http_error")


def error_envelope(
    status_code: int,
    message: str,
    details: list[dict[str, str]] | None = None,
    *,
    code: str | None = None,
) -> dict[str, Any]:
    """Standard error envelope shared by DRF, middleware and Django handlers."""
    return error_payload(
        code or error_code_for_status(status_code),
        message or f"HTTP {status_code}",
        details,
    )


class ServiceUnavailable(drf_exceptions.APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "Service unavailable"
    default_code = "service_unavailable"


class UnprocessableEntity(drf_exceptions.APIException):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = "Request validation failed"
    default_code = "validation_failed"


class PayloadTooLarge(drf_exceptions.APIException):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    default_detail = "Upload too large"
    default_code = "payload_too_large"


def _flatten_details(detail: Any, prefix: str = "") -> Iterator[dict[str, str]]:
    if isinstance(detail, dict):
        for key, value in detail.items():
            field = f"{prefix}.{key}" if prefix else str(key)
            yield from _flatten_details(value, field)
    elif isinstance(detail, (list, tuple)):
        for index, item in enumerate(detail):
            if isinstance(item, (dict, list, tuple)):
                child_prefix = f"{prefix}.{index}" if prefix else str(index)
                yield from _flatten_details(item, child_prefix)
            else:
                yield {"field": prefix or "non_field_errors", "reason": str(item)}
    else:
        yield {"field": prefix or "non_field_errors", "reason": str(detail)}


def error_envelope_handler(exc: Exception, context: dict) -> Response | None:
    if isinstance(exc, IntegrityError):
        # Foreign-key/unique violations that slipped past view pre-validation.
        # Generic message on purpose: never leak SQL or constraint names.
        return Response(
            error_envelope(422, "Request references an invalid or conflicting record"),
            status=422,
        )
    if isinstance(exc, drf_exceptions.ValidationError):
        return Response(
            error_envelope(
                422,
                "Request validation failed",
                list(_flatten_details(exc.detail)),
            ),
            status=422,
        )
    if isinstance(exc, drf_exceptions.ParseError):
        return Response(
            error_envelope(
                422,
                "Request validation failed",
                [{"field": "body", "reason": "malformed JSON"}],
            ),
            status=422,
        )
    response = drf_exception_handler(exc, context)
    if response is None:
        return None
    status_code = response.status_code
    data = response.data
    if isinstance(data, dict) and "detail" in data:
        message = str(data["detail"])
    elif isinstance(data, list):
        message = "; ".join(str(item) for item in data)
    else:
        message = str(data)
    # APIExceptions may override the status-derived code (e.g. the two 409
    # idempotency errors); every other error keeps the contract's code table.
    return Response(
        error_envelope(
            status_code, message, code=getattr(exc, "error_code", None)
        ),
        status=status_code,
    )


def bad_request_view(request: Any, exception: Exception | None = None) -> JsonResponse:
    """Django 400 handler; oversized request bodies map to the 413 envelope."""
    if isinstance(exception, RequestDataTooBig):
        return JsonResponse(error_envelope(413, "Request body too large"), status=413)
    return JsonResponse(error_envelope(400, "Bad Request"), status=400)


def not_found_view(request: Any, exception: Exception | None = None) -> JsonResponse:
    """Django's URL-resolution 404, in the same envelope as view errors."""
    return JsonResponse(error_envelope(404, "Not Found"), status=404)


def server_error_view(request: Any) -> JsonResponse:
    return JsonResponse(error_envelope(500, "Internal Server Error"), status=500)
