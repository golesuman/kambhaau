"""Tests for the purge_ingest_jobs retention command (frozen timestamps)."""

from __future__ import annotations

import io
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from catalog.models import IngestionJob, PriceHistory, ShopPrice
from tests.conftest import make_price, make_product, make_shop, make_user

pytestmark = pytest.mark.django_db


def _job(
    user,
    *,
    status: str,
    shop=None,
    age_days: int = 0,
    input_type: str = "voice",
) -> IngestionJob:
    job = IngestionJob.objects.create(
        user=user,
        shop=shop,
        input_type=input_type,
        status=status,
        raw_extracted_json=[],
    )
    if age_days:
        IngestionJob.objects.filter(pk=job.pk).update(
            created_at=timezone.now() - timedelta(days=age_days)
        )
    return job


def test_purge_marks_stale_active_failed_and_deletes_old_terminal_jobs() -> None:
    user = make_user("9800000200")
    shop = make_shop("Retention Shop")
    product = make_product("Rice", name_ne=None, aliases=[])
    old_pending = _job(user, status="pending", age_days=20)
    old_processing = _job(user, status="processing", age_days=20)
    old_failed = _job(user, status="failed", age_days=20)
    old_completed = _job(user, status="completed", age_days=20, shop=shop)
    # Completed jobs' committed prices/history live outside ingestion_jobs.
    price = make_price(shop, product, 100.0)
    history = PriceHistory.objects.create(
        shop=shop,
        product=product,
        price_npr=Decimal("100.00"),
        source_type="merchant_manual",
        recorded_at=timezone.now(),
    )

    recent_pending = _job(user, status="pending", age_days=2)
    recent_failed = _job(user, status="failed", age_days=2)
    recent_completed = _job(user, status="completed", age_days=2, shop=shop)

    out = io.StringIO()
    call_command("purge_ingest_jobs", "--older-than-days", "14", stdout=out)

    # 2 stale active jobs marked failed, then all 3 aged failed jobs (old_failed
    # plus the 2 just marked) removed in the same deletion pass.
    assert (
        "Purge complete (older than 14 days; needs_review older than 30 days): "
        "marked_failed=2 deleted_failed=3 deleted_completed=1 "
        "deleted_needs_review=0" in out.getvalue()
    )
    remaining = set(IngestionJob.objects.values_list("id", flat=True))
    assert remaining == {recent_pending.id, recent_failed.id, recent_completed.id}
    assert old_pending.id not in remaining
    assert old_processing.id not in remaining
    assert old_failed.id not in remaining
    assert old_completed.id not in remaining

    # Committed prices/history are untouched by job deletion.
    assert ShopPrice.objects.filter(pk=price.pk).exists()
    assert PriceHistory.objects.filter(pk=history.pk).exists()

    # Immediate re-run reports zeros and changes nothing.
    again = io.StringIO()
    call_command("purge_ingest_jobs", "--older-than-days", "14", stdout=again)
    assert (
        "marked_failed=0 deleted_failed=0 deleted_completed=0 "
        "deleted_needs_review=0" in again.getvalue()
    )
    assert set(IngestionJob.objects.values_list("id", flat=True)) == remaining


def test_purge_default_retention_is_14_days() -> None:
    user = make_user("9800000201")
    old = _job(user, status="completed", age_days=15)
    recent = _job(user, status="completed", age_days=13)

    out = io.StringIO()
    call_command("purge_ingest_jobs", stdout=out)

    assert "Purge complete (older than 14 days; needs_review older than 30 days)" in out.getvalue()
    assert "deleted_completed=1" in out.getvalue()
    assert old.id not in set(IngestionJob.objects.values_list("id", flat=True))
    assert list(IngestionJob.objects.values_list("id", flat=True)) == [recent.id]


def test_purge_needs_review_uses_its_own_older_window() -> None:
    user = make_user("9800000202")
    old_review = _job(user, status="needs_review", age_days=31)
    recent_review = _job(user, status="needs_review", age_days=29)
    mid_review = _job(user, status="needs_review", age_days=10)

    out = io.StringIO()
    call_command("purge_ingest_jobs", stdout=out)

    assert "deleted_needs_review=1" in out.getvalue()
    remaining = set(IngestionJob.objects.values_list("id", flat=True))
    assert remaining == {recent_review.id, mid_review.id}
    assert old_review.id not in remaining

    # Custom --needs-review-days=7: both remaining needs_review jobs (29 and 10
    # days old) are older than 7 days, so both are deleted.
    custom = io.StringIO()
    call_command(
        "purge_ingest_jobs", "--needs-review-days", "7", stdout=custom
    )
    assert "needs_review older than 7 days" in custom.getvalue()
    assert "deleted_needs_review=2" in custom.getvalue()
    assert IngestionJob.objects.count() == 0


def test_purge_marks_processing_jobs_stuck_once_past_stuck_window() -> None:
    user = make_user("9800000203")
    stuck = _job(user, status="processing", age_days=0)
    IngestionJob.objects.filter(pk=stuck.pk).update(
        created_at=timezone.now() - timedelta(minutes=16)
    )
    fresh = _job(user, status="processing", age_days=0)
    IngestionJob.objects.filter(pk=fresh.pk).update(
        created_at=timezone.now() - timedelta(minutes=2)
    )

    out = io.StringIO()
    call_command("purge_ingest_jobs", stdout=out)

    # Stuck processing job is failed after INGEST_STUCK_MINUTES (default 15),
    # but is younger than the 14-day failed retention so the row stays visible.
    assert "marked_failed=1 deleted_failed=0" in out.getvalue()
    stuck.refresh_from_db()
    fresh.refresh_from_db()
    assert stuck.status == "failed"
    assert "stuck-job window" in stuck.error_message
    assert fresh.status == "processing"

    # --stuck-minutes overrides the threshold (fresh job is 2 minutes old).
    custom = io.StringIO()
    call_command("purge_ingest_jobs", "--stuck-minutes", "1", stdout=custom)
    assert "marked_failed=1" in custom.getvalue()
    fresh.refresh_from_db()
    assert fresh.status == "failed"


def test_purge_rejects_non_positive_days() -> None:
    with pytest.raises(CommandError):
        call_command("purge_ingest_jobs", "--older-than-days", "0")
    with pytest.raises(CommandError):
        call_command("purge_ingest_jobs", "--needs-review-days", "0")
    with pytest.raises(CommandError):
        call_command("purge_ingest_jobs", "--stuck-minutes", "0")
