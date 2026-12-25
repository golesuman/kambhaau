"""Uniform response envelope for every ``/api/v1`` endpoint.

Success::

    {"success": true, "data": {...}, "error": null, "meta": {}}

Error::

    {"success": false, "data": null,
     "error": {"code": "...", "message": "...", "details": [...]}, "meta": {}}

``data`` carries the endpoint-specific payload unchanged; ``meta`` is always an
object (reserved for pagination/request-id style cross-cutting data and empty
today). ``GET /health`` is the one deliberate exception: it stays plain
``{"status": "ok"}`` for probes.
"""

from __future__ import annotations

from typing import Any

from rest_framework import status as http_status
from rest_framework.response import Response


def success(
    data: Any,
    *,
    status: int = http_status.HTTP_200_OK,
    meta: dict[str, Any] | None = None,
) -> Response:
    """Wrap an endpoint payload in the standard success envelope."""
    return Response(
        {
            "success": True,
            "data": data,
            "error": None,
            "meta": meta if meta is not None else {},
        },
        status=status,
    )


def error_payload(
    code: str,
    message: str,
    details: list[dict[str, str]] | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the standard error envelope body (used by DRF/Django handlers)."""
    return {
        "success": False,
        "data": None,
        "error": {
            "code": code,
            "message": message,
            "details": details or [],
        },
        "meta": meta if meta is not None else {},
    }
