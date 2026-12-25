"""Transactional outbox: producer idempotency, claim leases, relay retries, command.

All tests run on the SQLite test DB with deterministic explicit ``now`` values
and patched Celery dispatch; no broker, Redis or worker is involved.
"""

from __future__ import annotations

import os
import signal
import threading
from datetime import datetime, timedelta, timezone
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from catalog.ids import new_uuid
from outbox.enums import OutboxAttemptOutcome, OutboxEventType, RelayCounts
from outbox.models import OutboxEvent
from outbox.relay import publish_outbox_batch, retry_backoff_seconds
from services.tasks import purge_outbox_task

pytestmark = pytest.mark.django_db

T0 = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
CLAIM_TIMEOUT = timedelta(seconds=60)


def _counts(
    *, claimed: int = 0, published: int = 0, retried: int = 0, failed: int = 0
) -> RelayCounts:
    return RelayCounts(
        claimed=claimed, published=published, retried=retried, failed=failed
    )


def _enqueue(
    *,
    event_type: OutboxEventType | str = OutboxEventType.INGESTION_REQUESTED,
    aggregate_id=None,
    payload: dict | None = None,
    dedupe_key: str | None = None,
    available_at: datetime | None = None,
) -> OutboxEvent:
    aggregate_id = aggregate_id or new_uuid()
    if payload is None:
        payload = {"job_id": str(aggregate_id)}
    return OutboxEvent.objects.enqueue(
        event_type,
        "ingestion_job",
        aggregate_id,
        payload,
        dedupe_key=dedupe_key,
        available_at=available_at or T0,
    )


def _patch_delay(monkeypatch, task_attr: str, recorder, *, error: Exception | None = None):
    def fake(job_id):
        recorder.append(job_id)
        if error is not None:
            raise error

    monkeypatch.setattr(f"services.tasks.{task_attr}.delay", fake)


# --- Producer side ----------------------------------------------------------
def test_enqueue_is_idempotent_on_dedupe_key_and_allows_null_keys() -> None:
    aggregate_id = new_uuid()
    first = _enqueue(
        aggregate_id=aggregate_id,
        dedupe_key="ingestion.requested:one",
        payload={"job_id": str(aggregate_id)},
    )
    duplicate = _enqueue(
        aggregate_id=new_uuid(),
        dedupe_key="ingestion.requested:one",
        payload={"job_id": "ignored"},
    )
    assert duplicate.pk == first.pk
    duplicate.refresh_from_db()
    assert duplicate.payload == {"job_id": str(aggregate_id)}
    assert OutboxEvent.objects.count() == 1

    another = _enqueue(dedupe_key="ingestion.requested:two")
    assert another.pk != first.pk

    # NULL dedupe_key is not unique: every enqueue inserts a fresh row.
    _enqueue(dedupe_key=None)
    _enqueue(dedupe_key=None)
    assert OutboxEvent.objects.filter(dedupe_key__isnull=True).count() == 2
    assert OutboxEvent.objects.count() == 4


def test_enqueue_dedupe_unique_conflict_is_caught_inside_outer_transaction() -> None:
    from django.db import transaction

    with transaction.atomic():
        first = _enqueue(dedupe_key="tx-key", aggregate_id=new_uuid())
        duplicate = _enqueue(
            dedupe_key="tx-key",
            aggregate_id=new_uuid(),
            payload={"job_id": "other"},
        )
        assert duplicate.pk == first.pk
        # The nested savepoint around the unique-conflict insert kept the
        # caller's transaction usable: another insert still succeeds.
        following = _enqueue(dedupe_key="tx-key-2")
        assert OutboxEvent.objects.filter(pk=following.pk).exists()
    assert OutboxEvent.objects.count() == 2
    assert OutboxEvent.objects.get(pk=first.pk).payload == first.payload



# --- Claim / lease semantics ------------------------------------------------
def test_claim_batch_claims_only_due_unclaimed_rows_and_honours_timeout() -> None:
    due = _enqueue(available_at=T0 - timedelta(seconds=5))
    future = _enqueue(available_at=T0 + timedelta(hours=1))
    published = _enqueue(available_at=T0)
    failed = _enqueue(available_at=T0)
    OutboxEvent.objects.filter(pk=published.pk).update(published_at=T0)
    OutboxEvent.objects.filter(pk=failed.pk).update(failed_at=T0)

    assert set(OutboxEvent.objects.pending().values_list("pk", flat=True)) == {
        due.pk,
        future.pk,
    }
    assert list(OutboxEvent.objects.due(T0).values_list("pk", flat=True)) == [due.pk]

    claimed = OutboxEvent.objects.claim_batch(10, T0, CLAIM_TIMEOUT)
    assert [row.pk for row in claimed] == [due.pk]
    due.refresh_from_db()
    assert due.claimed_at == T0
    assert list(OutboxEvent.objects.claim_batch(10, T0, CLAIM_TIMEOUT)) == []

    # A fresh lease is not claimable again until the timeout has elapsed.
    assert (
        list(
            OutboxEvent.objects.claim_batch(
                10, T0 + timedelta(seconds=59), CLAIM_TIMEOUT
            )
        )
        == []
    )
    reclaimed = OutboxEvent.objects.claim_batch(
        10, T0 + timedelta(seconds=60), CLAIM_TIMEOUT
    )
    assert [row.pk for row in reclaimed] == [due.pk]
    due.refresh_from_db()
    assert due.claimed_at == T0 + timedelta(seconds=60)
    future.refresh_from_db()
    assert future.claimed_at is None


def test_claim_batch_orders_by_availability_and_respects_limit() -> None:
    late = _enqueue(available_at=T0)
    early = _enqueue(available_at=T0 - timedelta(seconds=30))
    middle = _enqueue(available_at=T0 - timedelta(seconds=10))
    # Same available_at tie-break: created_at then id.
    OutboxEvent.objects.filter(pk=late.pk).update(created_at=T0 - timedelta(seconds=1))
    OutboxEvent.objects.filter(pk=early.pk).update(created_at=T0)
    OutboxEvent.objects.filter(pk=middle.pk).update(created_at=T0)

    first = OutboxEvent.objects.claim_batch(1, T0, CLAIM_TIMEOUT)
    assert [row.pk for row in first] == [early.pk]
    second = OutboxEvent.objects.claim_batch(2, T0, CLAIM_TIMEOUT)
    assert [row.pk for row in second] == [middle.pk, late.pk]
    assert OutboxEvent.objects.claim_batch(1, T0, CLAIM_TIMEOUT) == []
    assert OutboxEvent.objects.claim_batch(0, T0, CLAIM_TIMEOUT) == []


def test_mark_published_only_touches_pending_rows_and_clears_claim() -> None:
    event = _enqueue()
    OutboxEvent.objects.claim_batch(1, T0, CLAIM_TIMEOUT)
    now = T0 + timedelta(seconds=1)

    assert OutboxEvent.objects.mark_published([event.pk, new_uuid()], now) == 1
    event.refresh_from_db()
    assert event.published_at == now
    assert event.claimed_at is None
    assert event.failed_at is None
    assert OutboxEvent.objects.pending().count() == 0

    # Re-publishing a terminal row is a no-op.
    assert OutboxEvent.objects.mark_published([event.pk], now) == 0
    assert OutboxEvent.objects.mark_published([], now) == 0


def test_mark_attempt_failed_backs_off_then_dead_letters_and_truncates_error() -> None:
    event = _enqueue()
    OutboxEvent.objects.claim_batch(1, T0, CLAIM_TIMEOUT)

    result = OutboxEvent.objects.mark_attempt_failed(
        event.pk,
        error="RuntimeError: " + "x" * 5000,
        backoff_seconds=2,
        max_attempts=3,
        now=T0,
    )
    assert result is not None
    assert result.outcome is OutboxAttemptOutcome.RETRIED
    assert result.attempts == 1
    assert result.available_at == T0 + timedelta(seconds=2)
    assert result.failed_at is None
    event.refresh_from_db()
    assert event.attempts == 1
    assert event.claimed_at is None
    assert event.available_at == T0 + timedelta(seconds=2)
    assert event.failed_at is None and event.published_at is None
    assert len(event.last_error) == 1000

    # Not due before available_at.
    assert OutboxEvent.objects.claim_batch(1, T0 + timedelta(seconds=1), CLAIM_TIMEOUT) == []
    OutboxEvent.objects.claim_batch(1, T0 + timedelta(seconds=2), CLAIM_TIMEOUT)
    result = OutboxEvent.objects.mark_attempt_failed(
        event.pk, error="again", backoff_seconds=4, max_attempts=3, now=T0 + timedelta(seconds=2)
    )
    assert result is not None
    assert result.outcome is OutboxAttemptOutcome.RETRIED
    assert result.attempts == 2
    assert result.available_at == T0 + timedelta(seconds=6)
    assert result.failed_at is None
    event.refresh_from_db()
    assert event.attempts == 2
    assert event.available_at == T0 + timedelta(seconds=6)

    OutboxEvent.objects.claim_batch(1, T0 + timedelta(seconds=6), CLAIM_TIMEOUT)
    result = OutboxEvent.objects.mark_attempt_failed(
        event.pk, error="final", backoff_seconds=8, max_attempts=3, now=T0 + timedelta(seconds=6)
    )
    assert result is not None
    assert result.outcome is OutboxAttemptOutcome.FAILED
    assert result.attempts == 3
    assert result.available_at == T0 + timedelta(seconds=6)
    assert result.failed_at == T0 + timedelta(seconds=6)
    event.refresh_from_db()
    assert event.attempts == 3
    assert event.failed_at == T0 + timedelta(seconds=6)
    assert event.available_at == T0 + timedelta(seconds=6)
    assert event.claimed_at is None
    assert event.last_error == "final"
    assert OutboxEvent.objects.pending().count() == 0
    assert list(OutboxEvent.objects.due(T0 + timedelta(days=1))) == []

    # Terminal or unknown rows are left untouched.
    assert (
        OutboxEvent.objects.mark_attempt_failed(
            event.pk, error="late", backoff_seconds=1, max_attempts=5, now=T0 + timedelta(days=1)
        )
        is None
    )
    assert (
        OutboxEvent.objects.mark_attempt_failed(
            new_uuid(), error="missing", backoff_seconds=1, max_attempts=5, now=T0
        )
        is None
    )
    event.refresh_from_db()
    assert event.attempts == 3


# --- Relay ------------------------------------------------------------------
def test_publish_outbox_batch_dispatches_and_marks_published(monkeypatch) -> None:
    calls: list[str] = []
    _patch_delay(monkeypatch, "process_ingestion", calls)
    job_id = new_uuid()
    event = _enqueue(aggregate_id=job_id, payload={"job_id": str(job_id)})

    counts = publish_outbox_batch(now=T0)

    assert counts == _counts(claimed=1, published=1, retried=0, failed=0)
    assert calls == [str(job_id)]
    event.refresh_from_db()
    assert event.published_at == T0
    assert event.claimed_at is None
    assert event.attempts == 0
    assert event.last_error == ""
    # Second pass finds nothing due.
    assert publish_outbox_batch(now=T0) == _counts()


def test_relay_reclaims_an_abandoned_claim_after_the_claim_timeout(monkeypatch) -> None:
    calls: list[str] = []
    _patch_delay(monkeypatch, "process_ingestion", calls)
    job_id = new_uuid()
    event = _enqueue(aggregate_id=job_id, payload={"job_id": str(job_id)})

    # Simulated relay crash after claiming, before dispatching or recording.
    claimed = OutboxEvent.objects.claim_batch(10, T0, CLAIM_TIMEOUT)
    assert [row.pk for row in claimed] == [event.pk]

    still_leased = publish_outbox_batch(now=T0 + timedelta(seconds=30))
    assert still_leased == _counts(claimed=0, published=0, retried=0, failed=0)
    assert calls == []

    recovered = publish_outbox_batch(now=T0 + timedelta(seconds=60))
    assert recovered == _counts(claimed=1, published=1, retried=0, failed=0)
    assert calls == [str(job_id)]
    event.refresh_from_db()
    assert event.published_at == T0 + timedelta(seconds=60)
    assert event.claimed_at is None


def test_relay_backoff_sequence_dead_letters_at_max_attempts(settings, monkeypatch) -> None:
    settings.OUTBOX_MAX_ATTEMPTS = 3
    settings.OUTBOX_MAX_BACKOFF_SECONDS = 10
    calls: list[str] = []
    _patch_delay(
        monkeypatch, "process_ingestion", calls, error=RuntimeError("broker unreachable")
    )
    job_id = new_uuid()
    event = _enqueue(aggregate_id=job_id, payload={"job_id": str(job_id)})

    first = publish_outbox_batch(now=T0)
    assert first == _counts(claimed=1, published=0, retried=1, failed=0)
    event.refresh_from_db()
    assert event.attempts == 1
    assert event.claimed_at is None
    assert event.available_at == T0 + timedelta(seconds=2)  # 2^1
    assert event.last_error == "RuntimeError: broker unreachable"
    assert event.published_at is None and event.failed_at is None

    # Not due yet.
    assert publish_outbox_batch(now=T0 + timedelta(seconds=1)) == _counts()

    second = publish_outbox_batch(now=T0 + timedelta(seconds=2))
    assert second == _counts(claimed=1, published=0, retried=1, failed=0)
    event.refresh_from_db()
    assert event.attempts == 2
    assert event.available_at == T0 + timedelta(seconds=6)  # now + 2^2

    third = publish_outbox_batch(now=T0 + timedelta(seconds=6))
    assert third == _counts(claimed=1, published=0, retried=0, failed=1)
    event.refresh_from_db()
    assert event.attempts == 3
    assert event.failed_at == T0 + timedelta(seconds=6)
    assert event.available_at == T0 + timedelta(seconds=6)  # unchanged on dead-letter
    assert event.claimed_at is None
    assert event.last_error == "RuntimeError: broker unreachable"

    # Dead-lettered rows are never claimed again, even much later.
    assert publish_outbox_batch(now=T0 + timedelta(days=30)) == _counts()
    assert len(calls) == 3


def test_relay_backoff_is_capped_and_isolates_failing_events(settings, monkeypatch) -> None:
    settings.OUTBOX_MAX_BACKOFF_SECONDS = 3
    assert retry_backoff_seconds(1) == 2
    assert retry_backoff_seconds(2) == 3
    assert retry_backoff_seconds(20) == 3

    attempted: list[str] = []

    def fake(job_id: str) -> None:
        attempted.append(job_id)
        if job_id == "bad":
            raise ValueError("unknown handler failure")

    monkeypatch.setattr("services.tasks.process_ingestion.delay", fake)
    good = _enqueue(aggregate_id=new_uuid(), payload={"job_id": "good"})
    bad = _enqueue(aggregate_id=new_uuid(), payload={"job_id": "bad"})
    OutboxEvent.objects.filter(pk=bad.pk).update(created_at=T0)  # order: good then bad

    counts = publish_outbox_batch(now=T0)

    assert set(attempted) == {"good", "bad"}
    assert counts == _counts(claimed=2, published=1, retried=1, failed=0)
    good.refresh_from_db()
    bad.refresh_from_db()
    assert good.published_at == T0
    assert bad.published_at is None
    assert bad.attempts == 1
    assert bad.available_at == T0 + timedelta(seconds=2)  # 2^1, under the cap


def test_relay_retries_unknown_event_type_and_records_error(monkeypatch) -> None:
    event = _enqueue(event_type="bogus.event", payload={"job_id": "x"})
    counts = publish_outbox_batch(now=T0)
    assert counts == _counts(claimed=1, published=0, retried=1, failed=0)
    event.refresh_from_db()
    assert event.published_at is None
    assert event.attempts == 1
    assert "unknown outbox event_type" in event.last_error


def test_relay_retries_event_with_missing_payload_key(monkeypatch) -> None:
    event = _enqueue(payload={})
    counts = publish_outbox_batch(now=T0)
    assert counts == _counts(claimed=1, published=0, retried=1, failed=0)
    event.refresh_from_db()
    assert "payload missing 'job_id'" in event.last_error


# --- Command ----------------------------------------------------------------
def test_publish_outbox_command_runs_one_pass_and_prints_counts(monkeypatch) -> None:
    calls: list[str] = []
    _patch_delay(monkeypatch, "process_ingestion", calls)
    job_id = new_uuid()
    _enqueue(aggregate_id=job_id, payload={"job_id": str(job_id)})

    out = StringIO()
    call_command("publish_outbox", stdout=out)
    assert out.getvalue().strip() == (
        "Outbox relay: claimed=1 published=1 retried=0 failed=0"
    )
    assert calls == [str(job_id)]

    again = StringIO()
    call_command("publish_outbox", "--once", "--batch-size", "5", stdout=again)
    assert again.getvalue().strip() == (
        "Outbox relay: claimed=0 published=0 retried=0 failed=0"
    )


def test_publish_outbox_command_rejects_invalid_options() -> None:
    with pytest.raises(CommandError, match="mutually exclusive"):
        call_command("publish_outbox", "--loop", "--once")
    with pytest.raises(CommandError, match="--interval must be > 0"):
        call_command("publish_outbox", "--interval", "0")
    with pytest.raises(CommandError, match="--batch-size must be >= 1"):
        call_command("publish_outbox", "--batch-size", "0")


def test_publish_outbox_loop_survives_errors_and_stops_on_sigterm(monkeypatch) -> None:
    assert threading.current_thread() is threading.main_thread()
    calls = {"n": 0}

    def fake_batch(batch_size):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database blip")
        os.kill(os.getpid(), signal.SIGTERM)
        return _counts(claimed=1, published=1, retried=0, failed=0)

    monkeypatch.setattr(
        "outbox.management.commands.publish_outbox.publish_outbox_batch", fake_batch
    )
    out, err = StringIO(), StringIO()
    call_command(
        "publish_outbox", "--loop", "--interval", "0.01", stdout=out, stderr=err
    )

    assert calls["n"] == 2
    assert "warning: outbox relay pass failed: RuntimeError: database blip" in err.getvalue()
    assert "Outbox relay: claimed=1 published=1 retried=0 failed=0" in out.getvalue()
    assert "Outbox relay stopped" in out.getvalue()


# --- Retention task ---------------------------------------------------------
def test_purge_outbox_task_deletes_only_expired_terminal_rows(settings) -> None:
    settings.OUTBOX_RETENTION_DAYS = 7
    settings.OUTBOX_FAILED_RETENTION_DAYS = 30
    now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)

    def make(*, age_days: int, published: bool = False, failed: bool = False) -> OutboxEvent:
        event = _enqueue()
        terminal_at = now - timedelta(days=age_days)
        OutboxEvent.objects.filter(pk=event.pk).update(
            created_at=terminal_at - timedelta(days=1),
            published_at=terminal_at if published else None,
            failed_at=terminal_at if failed else None,
        )
        return event

    old_published = make(age_days=8, published=True)  # deleted (> 7 days)
    recent_published = make(age_days=6, published=True)  # kept
    old_failed = make(age_days=31, failed=True)  # deleted (> 30 days)
    recent_failed = make(age_days=20, failed=True)  # kept
    old_pending = make(age_days=100)  # kept: never terminal
    retrying = make(age_days=100)  # kept: attempts in progress, not terminal
    OutboxEvent.objects.filter(pk=retrying.pk).update(attempts=2)

    with timezone_override(now):
        counts = purge_outbox_task()

    assert counts == {"deleted_published": 1, "deleted_failed": 1}
    remaining = set(OutboxEvent.objects.values_list("pk", flat=True))
    assert remaining == {
        recent_published.pk,
        recent_failed.pk,
        old_pending.pk,
        retrying.pk,
    }
    assert old_published.pk not in remaining
    assert old_failed.pk not in remaining

    with timezone_override(now):
        assert purge_outbox_task() == {"deleted_published": 0, "deleted_failed": 0}


class timezone_override:
    """Temporarily freeze ``django.utils.timezone.now`` for ``purge_outbox_task``."""

    def __init__(self, frozen: datetime) -> None:
        self.frozen = frozen
        self._real = None

    def __enter__(self):
        from django.utils import timezone

        self._real = timezone.now
        timezone.now = lambda: self.frozen
        return self

    def __exit__(self, *exc_info) -> None:
        from django.utils import timezone

        timezone.now = self._real
