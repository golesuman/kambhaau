"""Request-body size guard that runs before DRF parsers or upload handlers.

Django decides whether to spool multipart uploads to a temporary file based on
the upload handler configuration and body size. This middleware rejects unsafe
requests whose ``Content-Length`` exceeds ``MAX_REQUEST_BODY_BYTES`` with the
413 error envelope *without touching the body, POST, or FILES*, so oversized
requests never reach multipart parsing or disk spooling.

Requests without ``Content-Length`` (chunked transfer encoding) cannot be
screened from headers. JSON/form bodies over Django's
``DATA_UPLOAD_MAX_MEMORY_SIZE`` still raise ``RequestDataTooBig``, mapped to 413
by ``handler400``. On Django 5.2 a chunked *multipart* request without a
Content-Length is parsed as an empty POST/FILES (no 413 and no spool); ingest
views then return the normal 422 missing-file validation error. The in-view
``MAX_UPLOAD_BYTES`` check applies only to accepted files that were read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.conf import settings
from django.http import JsonResponse

from api.exceptions import error_envelope

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
DEFAULT_MAX_REQUEST_BODY_BYTES = 10_000_000 + 65_536


class PayloadTooLargeMiddleware:
    def __init__(self, get_response: Callable[[Any], Any]) -> None:
        self.get_response = get_response

    def __call__(self, request: Any) -> Any:
        if request.method in _UNSAFE_METHODS:
            content_length = _content_length(request)
            limit = getattr(
                settings, "MAX_REQUEST_BODY_BYTES", DEFAULT_MAX_REQUEST_BODY_BYTES
            )
            if content_length > limit:
                return JsonResponse(
                    error_envelope(413, "upload too large"), status=413
                )
        return self.get_response(request)


def _content_length(request: Any) -> int:
    raw = request.META.get("CONTENT_LENGTH")
    if not raw:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0
