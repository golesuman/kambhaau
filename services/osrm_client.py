"""OSRM HTTP client with a strict timeout and deterministic Haversine fallback."""

from __future__ import annotations

from collections.abc import Sequence

import httpx
from django.conf import settings

from services.optimizer import Point, RouteResult, fallback_route


class OSRMRouter:
    def __init__(
        self, base_url: str | None = None, timeout: float | None = None
    ) -> None:
        self.base_url = (
            base_url or getattr(settings, "OSRM_BASE_URL", "http://localhost:5000")
        ).rstrip("/")
        self.timeout = timeout or getattr(settings, "OSRM_TIMEOUT_SECONDS", 3.0)

    def route(self, waypoints: Sequence[Point]) -> RouteResult:
        if len(waypoints) < 2:
            return fallback_route(waypoints)
        coordinates = ";".join(f"{lng:.7f},{lat:.7f}" for lat, lng in waypoints)
        url = f"{self.base_url}/route/v1/driving/{coordinates}"
        try:
            with httpx.Client(timeout=self.timeout) as client:
                response = client.get(
                    url, params={"overview": "false", "steps": "false"}
                )
                response.raise_for_status()
                payload = response.json()
            distance_m = float(payload["routes"][0]["distance"])
            if distance_m <= 0:
                raise ValueError("empty OSRM route")
            return RouteResult(km=distance_m / 1000.0, source="osrm")
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
            return fallback_route(waypoints)
