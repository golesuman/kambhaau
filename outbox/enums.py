"""Typed event/outcome vocabulary and result records for the outbox.

String values are the persisted/JSON/logged forms; Python code compares enums
and consumes frozen dataclasses instead of bare strings or raw dicts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class OutboxEventType(StrEnum):
    INGESTION_REQUESTED = "ingestion.requested"
    SHOP_REGISTERED = "shop.registered"


class OutboxAggregateType(StrEnum):
    INGESTION_JOB = "ingestion_job"
    SHOP = "shop"


class OutboxAttemptOutcome(StrEnum):
    RETRIED = "retried"
    FAILED = "failed"


@dataclass(frozen=True)
class RelayCounts:
    """Outcome counts for one relay pass."""

    claimed: int = 0
    published: int = 0
    retried: int = 0
    failed: int = 0

    def has_activity(self) -> bool:
        return bool(self.claimed or self.published or self.retried or self.failed)


@dataclass(frozen=True)
class AttemptResult:
    """What ``mark_attempt_failed`` recorded for one failed dispatch."""

    outcome: OutboxAttemptOutcome
    attempts: int
    available_at: datetime
    failed_at: datetime | None
