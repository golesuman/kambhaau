"""Database-backed ingestion job store over the ``IngestionJob`` model.

Jobs live in the database so every Gunicorn worker can read and confirm the same
job. Extracted items (already redacted) are persisted as JSON dicts in
``IngestionJob.raw_extracted_json``; raw upload bytes are never stored in the
database or written to disk.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any, Literal

from catalog.models import IngestionJob, User

InputType = Literal["voice", "receipt_photo", "shelf_photo", "shopping_list_photo"]

# Internal submitter used until real phone/OTP auth exists. Jobs need a NOT NULL
# user_id FK; real submissions by this user are stored as submitted_by=NULL.
DEMO_USER_PHONE = "0000000000"
DEMO_USER_NAME = "Demo submitter"


class JobStatus(str, Enum):
    pending = "pending"
    processing = "processing"
    needs_review = "needs_review"
    completed = "completed"
    failed = "failed"

    def __str__(self) -> str:
        return self.value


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


def create_job(*, input_type: InputType, shop_id: str | None = None) -> IngestionJob:
    """Persist a new pending job (multi-worker safe; no in-memory state)."""
    return IngestionJob.objects.using("default").create(
        user=get_demo_user(),
        shop_id=shop_id,
        input_type=input_type,
        status=JobStatus.pending.value,
    )


def get_job(job_id: str) -> IngestionJob | None:
    return IngestionJob.objects.by_id(job_id).first()


def items_from_job(job: IngestionJob) -> list[IngestItem]:
    """Rebuild ingest items from the persisted redacted JSON list."""
    raw_items = job.raw_extracted_json or []
    return [IngestItem(**entry) for entry in raw_items if isinstance(entry, dict)]


def items_to_json(items: list[IngestItem]) -> list[dict[str, Any]]:
    return [asdict(item) for item in items]
