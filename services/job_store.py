"""Database-backed ingestion job store over the ``IngestionJob`` model.

Jobs live in the database so Gunicorn workers, the outbox relay and Celery
workers share them. The request process stages redacted candidate dicts in
``pending_input_json``; the worker writes final redacted items to
``raw_extracted_json``. Raw upload bytes are never stored or written to disk.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

from catalog.models import IngestionJob, User

# Internal submitter used until real phone/OTP auth exists. Jobs need a NOT NULL
# user_id FK; real submissions by this user are stored as submitted_by=NULL.
DEMO_USER_PHONE = "0000000000"
DEMO_USER_NAME = "Demo submitter"


class InputType(StrEnum):
    VOICE = "voice"
    RECEIPT_PHOTO = "receipt_photo"
    SHELF_PHOTO = "shelf_photo"
    SHOPPING_LIST_PHOTO = "shopping_list_photo"


class JobStatus(StrEnum):
    pending = "pending"
    processing = "processing"
    needs_review = "needs_review"
    completed = "completed"
    failed = "failed"

    def __str__(self) -> str:
        return self.value


class SourceType(StrEnum):
    MERCHANT_MANUAL = "merchant_manual"
    MERCHANT_VOICE = "merchant_voice"
    MERCHANT_OCR = "merchant_ocr"
    CROWD_RECEIPT = "crowd_receipt"
    CROWD_MANUAL = "crowd_manual"


@dataclass
class IngestItem:
    raw_name: str
    normalized_name: str
    brand: str | None
    unit_value: float | None
    unit_type: str | None
    qty: float
    price_npr: float
    suggested_product_id: str | None = None
    similarity: float | None = None
    confidence: float = 0.0
    needs_review: bool = True


def get_demo_user() -> User:
    """Return (creating lazily on the primary) the internal demo submitter row."""
    user, _created = (
        User.objects.using("default")
        .get_or_create(
            phone_number=DEMO_USER_PHONE,
            defaults={"full_name": DEMO_USER_NAME, "role": "shopper"},
        )
    )
    return user


def create_job(
    *,
    input_type: InputType | str,
    shop_id: str | None = None,
    pending_input: list[dict[str, Any]] | None = None,
    using: str = "default",
) -> IngestionJob:
    """Persist a new pending job (multi-worker safe; no in-memory state).

    ``pending_input`` is the redacted candidate list staged for the background
    worker (see ``services.ingest.stage_candidates``); raw bytes never reach here.
    """
    return IngestionJob.objects.using(using).create(
        user=get_demo_user(),
        shop_id=shop_id,
        input_type=str(input_type),
        status=JobStatus.pending.value,
        pending_input_json=pending_input,
    )


def get_job(job_id: str) -> IngestionJob | None:
    return IngestionJob.objects.by_id(job_id).first()


def items_from_job(job: IngestionJob) -> list[IngestItem]:
    """Rebuild ingest items from the persisted redacted JSON list."""
    raw_items = job.raw_extracted_json or []
    return [IngestItem(**entry) for entry in raw_items if isinstance(entry, dict)]


def items_to_json(items: list[IngestItem]) -> list[dict[str, Any]]:
    return [asdict(item) for item in items]
