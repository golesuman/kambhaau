"""In-process ingestion job store for the local/MVP runtime.

The API and the inline extractor share the ``JobRecord`` contract; production
can replace this module with Redis/Postgres persistence without changing the
routes. Jobs are processed inline in the request (see ``services.ingest``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from catalog.ids import uuid7_string

InputType = Literal["voice", "receipt_photo", "shelf_photo", "shopping_list_photo"]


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


@dataclass
class JobRecord:
    job_id: str
    user_id: str
    input_type: InputType
    status: JobStatus = JobStatus.pending
    shop_id: str | None = None
    temp_path: str | None = None
    raw_payload: bytes = b""
    items: list[IngestItem] = field(default_factory=list)
    error_message: str | None = None


_JOBS: dict[str, JobRecord] = {}


def DEMO_USER_ID() -> str:
    """Stable non-personal id used until real phone/OTP auth lands."""
    return "00000000-0000-7000-8000-000000000000"


def create_job(
    *,
    input_type: InputType,
    raw_payload: bytes,
    shop_id: str | None = None,
    temp_path: str | None = None,
) -> JobRecord:
    job = JobRecord(
        job_id=uuid7_string(),
        user_id=DEMO_USER_ID(),
        input_type=input_type,
        shop_id=shop_id,
        temp_path=temp_path,
        raw_payload=raw_payload,
    )
    _JOBS[job.job_id] = job
    return job


def get_job(job_id: str) -> JobRecord | None:
    return _JOBS.get(job_id)


def clear() -> None:
    """Test helper: reset job state without touching other modules."""
    _JOBS.clear()
