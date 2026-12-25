"""Outbox relay: claim due events, dispatch Celery tasks, record outcomes.

Dispatch happens outside any database transaction. Each claimed row is
dispatched individually: success marks it published, any exception increments
``attempts`` and either schedules exponential backoff (``2^attempts`` seconds,
capped by ``OUTBOX_MAX_BACKOFF_SECONDS``) or dead-letters the row at
``OUTBOX_MAX_ATTEMPTS``. At-least-once delivery is expected: the broker/task
side must be idempotent, which the event handlers are.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.utils import timezone

from outbox.enums import (
    OutboxAttemptOutcome,
    OutboxEventType,
    RelayCounts,
)
from outbox.models import OutboxEvent

logger = logging.getLogger(__name__)

_EVENT_HANDLERS = {
    OutboxEventType.INGESTION_REQUESTED: ("process_ingestion", "job_id"),
    OutboxEventType.SHOP_REGISTERED: ("sync_shop_geo", "shop_id"),
}


def dispatch_event(event: Any) -> None:
    """Enqueue the Celery task for ``event`` (no DB transaction is held)."""
    from services import tasks

    try:
        event_type = OutboxEventType(event.event_type)
    except ValueError as exc:
        raise ValueError(f"unknown outbox event_type: {event.event_type!r}") from exc
    handler = _EVENT_HANDLERS[event_type]
    task_name, payload_key = handler
    task = getattr(tasks, task_name)
    target = (event.payload or {}).get(payload_key)
    if not target:
        raise ValueError(
            f"outbox event {event.id} ({event.event_type}) payload missing {payload_key!r}"
        )
    task.delay(str(target))


def retry_backoff_seconds(attempts: int) -> int:
    """Exponential backoff for a failed dispatch: ``min(2^attempts, cap)``."""
    cap = int(settings.OUTBOX_MAX_BACKOFF_SECONDS)
    return min(2 ** max(1, int(attempts)), max(1, cap))


def publish_outbox_batch(
    batch_size: int | None = None, *, now: datetime | None = None
) -> RelayCounts:
    """Run one relay pass and return typed :class:`RelayCounts`.

    Claims via :meth:`OutboxEventQuerySet.claim_batch` (committed before any
    dispatch), then for every row calls :func:`dispatch_event`. Dispatch
    exceptions never abort the pass; the row is retried/dead-lettered instead.
    """
    now = now or timezone.now()
    size = settings.OUTBOX_BATCH_SIZE if batch_size is None else int(batch_size)
    claim_timeout = timedelta(seconds=settings.OUTBOX_CLAIM_TIMEOUT_SECONDS)
    events = OutboxEvent.objects.claim_batch(size, now, claim_timeout)
    published = retried = failed = 0
    for event in events:
        try:
            dispatch_event(event)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            result = OutboxEvent.objects.mark_attempt_failed(
                event.pk,
                error=error,
                backoff_seconds=retry_backoff_seconds(event.attempts + 1),
                max_attempts=settings.OUTBOX_MAX_ATTEMPTS,
                now=now,
            )
            logger.warning(
                "outbox.dispatch_failed event_id=%s event_type=%s attempts=%s "
                "outcome=%s error=%s",
                event.pk,
                event.event_type,
                event.attempts + 1,
                result.outcome.value if result else "unrecorded",
                error,
            )
            if result is None:
                continue
            if result.outcome is OutboxAttemptOutcome.RETRIED:
                retried += 1
            elif result.outcome is OutboxAttemptOutcome.FAILED:
                failed += 1
        else:
            if OutboxEvent.objects.mark_published([event.pk], now):
                published += 1
            logger.info(
                "outbox.published event_id=%s event_type=%s",
                event.pk,
                event.event_type,
            )
    return RelayCounts(
        claimed=len(events), published=published, retried=retried, failed=failed
    )


class _DeferredOutbox:
    """Collects eager dispatch requests until the outermost transaction ends."""

    __slots__ = ("requested",)

    def __init__(self) -> None:
        self.requested = False

    def request(self) -> None:
        self.requested = True

    def cancel(self) -> None:
        """Do not dispatch (the surrounding transaction returned a rollback)."""
        self.requested = False


_deferred_dispatch: ContextVar[_DeferredOutbox | None] = ContextVar(
    "outbox_deferred_dispatch", default=None
)


def _run_eager_relay() -> RelayCounts | None:
    try:
        return publish_outbox_batch()
    except Exception:
        # The domain write + outbox row may already be committed. A secondary
        # failure while running the eager relay (e.g. transient DB error) must
        # not turn a committed request into a 500; the row stays pending for
        # the next eager pass or the production relay.
        logger.warning(
            "outbox.eager_relay_failed; committed rows remain pending",
            exc_info=True,
        )
        return None


@contextmanager
def defer_outbox_dispatch() -> Iterator[_DeferredOutbox]:
    """Hold eager relay calls until the code inside the ``with`` succeeds.

    Wrap an outer database transaction (e.g. the idempotency claim/handler/
    complete atomic). While active, :func:`schedule_outbox_dispatch` only marks
    dispatch as requested; the eager relay pass runs once after the ``with``
    block exits normally, so work queued by a handler that is later rolled back
    never reaches Redis/broker. Exceptions discard the request; callers that
    return a non-2xx response after rolling back must call ``cancel()``.
    """
    deferred = _DeferredOutbox()
    token = _deferred_dispatch.set(deferred)
    try:
        yield deferred
    except BaseException:
        raise
    else:
        if deferred.requested:
            _run_eager_relay()
    finally:
        _deferred_dispatch.reset(token)


def schedule_outbox_dispatch() -> RelayCounts | None:
    """Local/test deterministic dispatch: run one relay pass when eager.

    Call this immediately *after* the producer transaction closes. In
    production (``CELERY_TASK_ALWAYS_EAGER=false``) it is a no-op and the
    ``relay`` process publishes the committed rows. In local/test
    (``CELERY_TASK_ALWAYS_EAGER=true``) it dispatches inline, so no Redis,
    broker or worker is required. When called inside :func:`defer_outbox_dispatch`
    (the idempotency-enclosing outer transaction) the pass is deferred until
    that outer block commits successfully; this returns ``None`` then.
    """
    if not settings.CELERY_TASK_ALWAYS_EAGER:
        return None
    deferred = _deferred_dispatch.get()
    if deferred is not None:
        deferred.request()
        return None
    return _run_eager_relay()
