"""Meilisearch read index for product autocomplete (optional backend, sync).

Meilisearch is a derived index: PostgreSQL remains authoritative. The index is
rebuilt once per deployment start (``manage.py rebuild_read_indexes``); if Meili
is unavailable or unready, ``CanonicalProductQuerySet.search_candidates`` falls
back to the SQL search path.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from enum import StrEnum
from functools import lru_cache
from typing import Any

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)

INDEX = "canonical_products"
PROBE_TTL_SECONDS = 30.0
ATTRIBUTES = [
    "id",
    "name_en",
    "name_ne",
    "brand",
    "category",
    "unit_value",
    "unit_type",
    "aliases",
]
BATCH_SIZE = 1000
SEARCHABLE_ATTRIBUTES = ["name_en", "name_ne", "aliases", "brand", "category"]
FILTERABLE_ATTRIBUTES = ["category", "unit_type"]


class MeiliTaskStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class MeiliProductIndex:
    def __init__(
        self,
        url: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
        client: Any = None,
        probe_ttl_seconds: float = PROBE_TTL_SECONDS,
    ) -> None:
        base = (
            url or getattr(settings, "MEILI_URL", "http://meilisearch:7700")
        ).rstrip("/")
        key = api_key or getattr(settings, "MEILI_MASTER_KEY", "")
        self._client = client or httpx.Client(
            base_url=base,
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout or getattr(settings, "MEILI_TIMEOUT_SECONDS", 3.0),
        )
        self._probe_ttl_seconds = probe_ttl_seconds
        self._probe_result: bool | None = None
        self._probe_at = 0.0

    def is_ready(self) -> bool:
        """Lazily probe the index per process (cached briefly); never from env state.

        The entrypoint process that ran ``rebuild_read_indexes`` is not the
        Gunicorn worker answering requests, so readiness is probed on first use.
        """
        now = time.monotonic()
        if (
            self._probe_result is not None
            and now - self._probe_at < self._probe_ttl_seconds
        ):
            return self._probe_result
        try:
            response = self._client.get(f"/indexes/{INDEX}")
            self._probe_result = response.status_code == 200
        except Exception:
            logger.warning("meilisearch readiness probe failed", exc_info=True)
            self._probe_result = False
        self._probe_at = now
        return self._probe_result

    def search(self, query: str, limit: int) -> list[Any] | None:
        """Return unsaved CanonicalProduct hits, or None when the index is unavailable."""
        response = self._client.post(
            f"/indexes/{INDEX}/search",
            json={"q": query, "limit": limit, "attributesToRetrieve": ATTRIBUTES},
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return [self._as_product(hit) for hit in response.json().get("hits", [])]

    def rebuild(self, products: Sequence[Any]) -> int:
        existing = self._client.get(f"/indexes/{INDEX}")
        if existing.status_code != 200:
            created = self._client.post(
                "/indexes", json={"uid": INDEX, "primaryKey": "id"}
            )
            created.raise_for_status()
            self._wait_task(created.json().get("taskUid"))

        configured = self._client.patch(
            f"/indexes/{INDEX}/settings",
            json={
                "searchableAttributes": SEARCHABLE_ATTRIBUTES,
                "filterableAttributes": FILTERABLE_ATTRIBUTES,
            },
        )
        configured.raise_for_status()
        self._wait_task(configured.json().get("taskUid"))

        last_task = None
        for start in range(0, len(products), BATCH_SIZE):
            batch = [
                self._as_document(product)
                for product in products[start : start + BATCH_SIZE]
            ]
            response = self._client.post(f"/indexes/{INDEX}/documents", json=batch)
            response.raise_for_status()
            last_task = response.json().get("taskUid")
        if last_task is not None:
            self._wait_task(last_task)
        self._probe_result = True
        self._probe_at = time.monotonic()
        return len(products)

    def _wait_task(self, task_uid: int | None, timeout_seconds: float = 60.0) -> None:
        if task_uid is None:
            return
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            response = self._client.get(f"/tasks/{task_uid}")
            response.raise_for_status()
            payload = response.json()
            status = payload.get("status")
            if status == MeiliTaskStatus.SUCCEEDED:
                return
            if status == MeiliTaskStatus.FAILED:
                detail = payload.get("error", {}).get("message", "unknown error")
                raise RuntimeError(f"Meilisearch task {task_uid} failed: {detail}")
            time.sleep(0.1)
        raise TimeoutError(f"Meilisearch task {task_uid} timed out")

    def close(self) -> None:
        self._client.close()

    @staticmethod
    def _as_product(hit: dict) -> Any:
        from catalog.models import CanonicalProduct

        return CanonicalProduct(
            id=str(hit["id"]),
            name_en=str(hit.get("name_en", "")),
            name_ne=hit.get("name_ne"),
            brand=hit.get("brand"),
            category=str(hit.get("category", "")),
            unit_value=float(hit.get("unit_value", 1)),
            unit_type=str(hit.get("unit_type", "pcs")),
            aliases=list(hit.get("aliases") or []),
        )

    @staticmethod
    def _as_document(product: Any) -> dict:
        return {
            "id": str(product.id),
            "name_en": product.name_en,
            "name_ne": product.name_ne or "",
            "brand": product.brand or "",
            "category": product.category,
            "unit_value": float(product.unit_value),
            "unit_type": product.unit_type,
            "aliases": list(product.aliases),
        }


@lru_cache(maxsize=1)
def get_meili_index() -> MeiliProductIndex:
    return MeiliProductIndex(
        getattr(settings, "MEILI_URL", "http://meilisearch:7700"),
        getattr(settings, "MEILI_MASTER_KEY", ""),
        getattr(settings, "MEILI_TIMEOUT_SECONDS", 3.0),
    )
