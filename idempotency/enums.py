"""Typed status/scope/claim vocabulary for the idempotency layer."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class IdempotencyStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class IdempotencyScope(StrEnum):
    PRICES_MANUAL = "prices.manual"
    SHOPS_CREATE = "shops.create"
    INGEST_CONFIRM = "ingest.confirm"


class IdempotencyClaimOutcome(StrEnum):
    CLAIMED = "claimed"
    REPLAY = "replay"
    CONFLICT = "conflict"
    IN_PROGRESS = "in_progress"


@dataclass(frozen=True)
class ClaimResult:
    record: Any
    outcome: IdempotencyClaimOutcome
