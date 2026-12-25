"""Multimodal ingestion with a deterministic local extractor (sync, inline).

Live Gemini/Whisper adapters are enabled by env keys in a later phase; unit
tests and local runs never call an external AI service. Jobs execute inline in
the API process because the in-process job store is not shared with a worker.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from services.job_store import (
    DEMO_USER_ID,
    IngestItem,
    JobRecord,
    JobStatus,
    get_job,
)
from services.matcher import MATCH_THRESHOLD, resolve_product
from services.privacy import purge_upload, redact_pii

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


def process_job(job_id: str) -> JobRecord | None:
    """Extract, redact, resolve, and purge a job's raw payload."""
    from catalog.models import CanonicalProduct

    job = get_job(job_id)
    if job is None:
        return None
    job.status = JobStatus.processing
    job.items = []
    job.error_message = None
    try:
        raw_items = extract_candidates(job.raw_payload)
        if not raw_items:
            job.status = JobStatus.failed
            job.error_message = "extraction produced no line items"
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
                    brand=extracted.brand,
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
        job.items = items
        job.status = (
            JobStatus.needs_review
            if any(item.needs_review for item in items)
            else JobStatus.completed
        )
    except Exception as exc:  # worker must record failure, not lose the job
        job.items = []
        job.status = JobStatus.failed
        job.error_message = f"extraction failed: {type(exc).__name__}"
    finally:
        if job.temp_path:
            purge_upload(job.temp_path)
            job.temp_path = None
        job.raw_payload = b""
    return job


def confirm_job(job_id: str, resolutions: Sequence[ConfirmResolution]) -> JobRecord:
    """Commit confirmed/edited items as prices, history and trust in one transaction."""
    from django.db import router, transaction

    from catalog.models import ShopPrice, User

    job = get_job(job_id)
    if job is None:
        raise KeyError(job_id)
    if job.status == JobStatus.completed:
        return job  # idempotent replay: no side effects on an already committed job
    if job.status != JobStatus.needs_review:
        raise ValueError(
            f"job must be in needs_review state to confirm (is {job.status.value})"
        )
    if not job.items:
        raise ValueError("job has no items to confirm")
    for resolution in resolutions:
        if not 0 <= resolution.item_index < len(job.items):
            raise ValueError(f"item_index {resolution.item_index} is out of range")
        item = job.items[resolution.item_index]
        item.suggested_product_id = resolution.canonical_product_id
        item.needs_review = False
    if any(item.needs_review for item in job.items):
        raise ValueError("all items need a canonical product before confirmation")
    if any(item.price_npr <= 0 for item in job.items):
        raise ValueError("all items need a positive price_npr before confirmation")

    # The placeholder demo user has no users row; writing its id as a FK would
    # violate the constraint. Real OTP auth will supply a real id in a later phase.
    submitted_by = None if job.user_id == DEMO_USER_ID() else job.user_id
    entries = [
        {
            "shop_id": job.shop_id,
            "product_id": str(item.suggested_product_id),
            "price_npr": item.price_npr,
            "source_type": _SOURCE_BY_INPUT.get(job.input_type, "crowd_manual"),
            "submitted_by": submitted_by,
            "confidence_score": item.confidence,
        }
        for item in job.items
    ]
    write_db = router.db_for_write(ShopPrice)
    with transaction.atomic(using=write_db):
        ShopPrice.objects.bulk_upsert_with_history(entries)
        if submitted_by is not None:
            User.objects.bump_trust(submitted_by)
    job.status = JobStatus.completed
    return job


def run_now(job_id: str) -> JobRecord | None:
    """Same-path inline execution used by the API."""
    return process_job(job_id)
