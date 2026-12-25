"""Multimodal ingestion with a deterministic local extractor (sync, inline).

Jobs are persisted through the ``IngestionJob`` model (see ``services.job_store``)
so any Gunicorn worker can read or confirm them. Extraction runs inline on the
request's in-memory upload bytes; raw bytes are never persisted or written to
disk. Live Gemini/Whisper adapters are enabled by env keys in a later phase.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from services.job_store import (
    IngestItem,
    JobStatus,
    get_demo_user,
    get_job,
    items_from_job,
    items_to_json,
)
from services.matcher import MATCH_THRESHOLD, resolve_product
from services.privacy import redact_pii

_SOURCE_BY_INPUT = {
    "voice": "merchant_voice",
    "receipt_photo": "crowd_receipt",
    "shelf_photo": "merchant_ocr",
    "shopping_list_photo": "crowd_manual",
}


@dataclass(frozen=True)
class ConfirmResolution:
    item_index: int
    canonical_product_id: str


@dataclass(frozen=True)
class ExtractedItem:
    """One strictly validated line from an extraction payload.

    ``price_npr`` is the amount the shopkeeper/shopper actually reported. It is
    deliberately separate from ``unit_value`` (package size), which used to be
    committed as the price by mistake.
    """

    raw_name: str
    normalized_name: str | None
    brand: str | None
    unit_value: float | None
    unit_type: str | None
    qty: float
    price_npr: float


def extract_candidates(payload: bytes) -> list[dict]:
    """Return strict line items from a transcript/JSON payload, or nothing."""
    text = payload.decode("utf-8", errors="ignore").strip()
    if not text:
        return []
    try:
        decoded = json.loads(text)
    except (ValueError, TypeError):
        return []
    if isinstance(decoded, dict):
        decoded = decoded.get("items", [])
    if not isinstance(decoded, list):
        return []
    return [entry for entry in decoded if isinstance(entry, dict)]


def _required_str(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _optional_str(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _number(value: Any, key: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be a number")
    if not isinstance(value, (int, float, str)):
        raise ValueError(f"{key} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{key} must be a finite number")
    return number


def _parse_extracted_item(raw: Mapping[str, Any]) -> ExtractedItem:
    """Port of the Pydantic ``ExtractedItem`` validation; unknown keys ignored."""
    raw_name = _required_str(raw, "raw_name")
    normalized_name = _optional_str(raw, "normalized_name")
    brand = _optional_str(raw, "brand")
    unit_value = (
        _number(raw["unit_value"], "unit_value")
        if raw.get("unit_value") is not None
        else None
    )
    unit_type = _optional_str(raw, "unit_type")
    qty = _number(raw.get("qty", 1.0), "qty")
    if "price_npr" not in raw or raw["price_npr"] is None:
        raise ValueError("price_npr is required")
    price_npr = _number(raw["price_npr"], "price_npr")
    if qty <= 0:
        raise ValueError("qty must be greater than zero")
    if price_npr <= 0:
        raise ValueError("price_npr must be greater than zero")
    return ExtractedItem(
        raw_name=raw_name,
        normalized_name=normalized_name,
        brand=brand,
        unit_value=unit_value,
        unit_type=unit_type,
        qty=qty,
        price_npr=price_npr,
    )


def _save_failure(job: Any, message: str) -> None:
    job.raw_extracted_json = []
    job.status = JobStatus.failed.value
    job.error_message = message
    job.save(update_fields=["raw_extracted_json", "status", "error_message"])


def process_job(job_id: str, payload: bytes) -> Any:
    """Extract, redact and resolve a job's in-memory payload; persist items.

    Every non-failed job ends in ``needs_review`` even when all items
    auto-matched: items are pre-resolved but prices are only written by
    confirmation (``committed_at`` marks the one-time commit).
    """
    from catalog.models import CanonicalProduct

    job = get_job(job_id)
    if job is None:
        return None
    job.status = JobStatus.processing.value
    job.error_message = None
    job.save(update_fields=["status", "error_message"])
    try:
        raw_items = extract_candidates(payload)
        if not raw_items:
            _save_failure(job, "extraction produced no line items")
            return job
        products = (
            CanonicalProduct.objects.all()
            .order_by("name_en")[:500]
            .execute_or_fallback()
        )
        candidates = [
            (
                str(product.id),
                f"{product.name_en} {float(product.unit_value)} {product.unit_type}",
            )
            for product in products
        ]
        items: list[IngestItem] = []
        for raw in raw_items:
            extracted = _parse_extracted_item(raw)
            normalized = extracted.normalized_name or extracted.raw_name
            product_id, similarity = resolve_product(candidates, normalized)
            # Never trust a confidence supplied by the client: an auto-match is a
            # confident exact decision, otherwise expose the raw match score.
            confidence = (
                1.0
                if product_id is not None and similarity >= MATCH_THRESHOLD
                else round(similarity, 3)
            )
            items.append(
                IngestItem(
                    raw_name=redact_pii(extracted.raw_name),
                    normalized_name=redact_pii(normalized),
                    brand=redact_pii(extracted.brand) if extracted.brand else None,
                    unit_value=extracted.unit_value,
                    unit_type=extracted.unit_type,
                    qty=extracted.qty,
                    price_npr=extracted.price_npr,
                    suggested_product_id=product_id,
                    similarity=round(similarity, 3),
                    confidence=confidence,
                    needs_review=product_id is None,
                )
            )
        job.raw_extracted_json = items_to_json(items)
        job.status = JobStatus.needs_review.value
        job.error_message = None
        job.save(update_fields=["raw_extracted_json", "status", "error_message"])
    except Exception as exc:  # worker must record failure, not lose the job
        _save_failure(job, f"extraction failed: {type(exc).__name__}")
    return job


def confirm_job(job_id: str, resolutions: Sequence[ConfirmResolution]) -> Any:
    """Commit confirmed/edited items once: prices, history and trust atomically."""
    from django.db import router, transaction
    from django.utils import timezone

    from catalog.models import IngestionJob, ShopPrice, User

    job = get_job(job_id)
    if job is None:
        raise KeyError(job_id)
    if job.committed_at is not None:
        return job  # idempotent replay: already committed, zero writes
    if job.status != JobStatus.needs_review.value:
        raise ValueError(
            f"job must be in needs_review state to confirm (is {job.status})"
        )
    items = items_from_job(job)
    if not items:
        raise ValueError("job has no items to confirm")
    for resolution in resolutions:
        if not 0 <= resolution.item_index < len(items):
            raise ValueError(f"item_index {resolution.item_index} is out of range")
        item = items[resolution.item_index]
        item.suggested_product_id = resolution.canonical_product_id
        item.needs_review = False
    if any(item.needs_review for item in items):
        raise ValueError("all items need a canonical product before confirmation")
    if any(item.price_npr <= 0 for item in items):
        raise ValueError("all items need a positive price_npr before confirmation")
    if not job.shop_id:
        raise ValueError("job has no shop_id; cannot commit prices")

    # The internal demo submitter has no real identity; store NULL as submitted_by
    # and skip its trust bump. Real users get the FK and the trust bump.
    demo_user = get_demo_user()
    submitted_by = None if str(job.user_id) == str(demo_user.id) else str(job.user_id)
    entries = [
        {
            "shop_id": str(job.shop_id),
            "product_id": str(item.suggested_product_id),
            "price_npr": item.price_npr,
            "source_type": _SOURCE_BY_INPUT.get(job.input_type, "crowd_manual"),
            "submitted_by": submitted_by,
            "confidence_score": item.confidence,
        }
        for item in items
    ]
    write_db = router.db_for_write(ShopPrice)
    now = timezone.now()
    with transaction.atomic(using=write_db):
        ShopPrice.objects.bulk_upsert_with_history(entries)
        if submitted_by is not None:
            User.objects.bump_trust(submitted_by)
        IngestionJob.objects.using(write_db).filter(pk=job.pk).update(
            raw_extracted_json=items_to_json(items),
            status=JobStatus.completed.value,
            error_message=None,
            committed_at=now,
            completed_at=now,
        )
    job.refresh_from_db(using=write_db)
    return job


def run_now(job_id: str, payload: bytes) -> Any:
    """Same-path inline execution used by the API."""
    return process_job(job_id, payload)
