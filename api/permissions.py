"""Shared DRF permissions."""

from __future__ import annotations

import secrets

from django.conf import settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission

from api.exceptions import ServiceUnavailable


class RequireAdmin(BasePermission):
    """Operator gate for merchant writes until SMS OTP verification exists.

    Fail closed: an unset ADMIN_TOKEN is an error in every environment except an
    explicit local dev mode. Only a configured token can authorize a write.
    """

    def has_permission(self, request, view) -> bool:
        expected = settings.ADMIN_TOKEN
        if not expected:
            if settings.ALLOW_INSECURE_DEV:
                return True
            raise ServiceUnavailable(
                "admin access unavailable: ADMIN_TOKEN is not configured"
            )
        supplied = request.headers.get("X-Admin-Token")
        if not supplied or not secrets.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8")
        ):
            raise PermissionDenied("admin token required")
        return True
