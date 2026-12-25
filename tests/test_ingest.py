"""Database-backed ingestion jobs: extraction, redaction, confirm-once semantics."""

from __future__ import annotations

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from catalog.ids import new_uuid
from catalog.managers import ShopPriceQuerySet, UserQuerySet
from catalog.models import IngestionJob, PriceHistory, ShopPrice, User
from services.ingest import ConfirmResolution, confirm_job
from services.job_store import DEMO_USER_PHONE, JobStatus, get_job, items_from_job
from tests.conftest import error_data, make_product, make_shop, make_user, success_data

pytestmark = pytest.mark.django_db

RICE_PRICE_NPR = 125.5
RICE_UNIT_VALUE = 1.0


def transcript(
    price_npr: float = RICE_PRICE_NPR,
    *,
    normalized: str = "Jeera Masino Rice 1 kg",
    raw_name: str = "call 9841234567 चामल",
    brand: str | None = None,
) -> bytes:
    return json.dumps(
        [
            {
                "raw_name": raw_name,
                "normalized_name": normalized,
                "qty": 2,
                "brand": brand,
                "unit_value": RICE_UNIT_VALUE,
                "unit_type": "kg",
                "price_npr": price_npr,
                "confidence": 0.99,  # client-supplied confidence must be ignored
            }
        ]
    ).encode()


def upload_voice(
    client,
    payload: bytes | None = None,
    *,
    content_type: str = "application/json",
    name: str = "note.json",
    shop_id: str | None = None,
):
    data = {
        "file": SimpleUploadedFile(
            name, transcript() if payload is None else payload, content_type=content_type
        )
    }
    if shop_id is not None:
        data["shop_id"] = shop_id
    return client.post("/api/v1/ingest/voice", data, format="multipart")


def upload_image(
    client,
    payload: bytes | None = None,
    *,
    input_type: str | None = None,
    content_type: str = "image/jpeg",
    name: str = "receipt.jpg",
    shop_id: str | None = None,
):
    data = {
        "file": SimpleUploadedFile(
            name, transcript() if payload is None else payload, content_type=content_type
        )
    }
    if input_type is not None:
        data["input_type"] = input_type
    if shop_id is not None:
        data["shop_id"] = shop_id
    return client.post("/api/v1/ingest/image", data, format="multipart")


def create_job(client, payload: bytes | None = None, *, shop_id: str | None = None):
    shop_id = shop_id or str(make_shop("Ingest Shop").id)
    response = upload_voice(client, payload, shop_id=shop_id)
    assert response.status_code == 202
    data = success_data(response)
    assert data["status"] == "pending"
    return data["job_id"], shop_id


def _confirm_url(job_id: str) -> str:
    return f"/api/v1/ingest/jobs/{job_id}/confirm"


def test_voice_job_persists_redacts_and_confirms(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    job_id, shop_id = create_job(client, transcript())

    # Persisted in the database, readable by an independent manager query.
    row = IngestionJob.objects.get(pk=job_id)
    assert row.status == JobStatus.needs_review.value
    assert row.input_type == "voice"
    assert row.committed_at is None
    assert row.completed_at is None
    assert str(row.shop_id) == shop_id
    assert row.user.phone_number == DEMO_USER_PHONE
    persisted = row.raw_extracted_json
    assert isinstance(persisted, list) and len(persisted) == 1
    assert "[PHONE_REDACTED]" in persisted[0]["raw_name"]
    assert "9841234567" not in json.dumps(persisted, ensure_ascii=False)
    assert persisted[0]["suggested_product_id"] is None

    job_response = client.get(f"/api/v1/ingest/jobs/{job_id}")
    assert job_response.status_code == 200
    payload = success_data(job_response)
    assert payload["job_id"] == job_id
    assert payload["input_type"] == "voice"
    assert payload["status"] == "needs_review"
    assert payload["error_message"] is None
    item = payload["items"][0]
    assert "9841234567" not in item["raw_name"]
    assert "[PHONE_REDACTED]" in item["raw_name"]
    assert item["price_npr"] == RICE_PRICE_NPR
    assert item["suggested_product_id"] is None
    assert item["needs_review"] is True
    assert item["confidence"] == pytest.approx(item["similarity"])
    assert item["confidence"] != 0.99  # client-supplied confidence ignored

    confirm = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert confirm.status_code == 200
    confirmed = success_data(confirm)
    assert confirmed["status"] == "completed"
    assert confirmed["items"][0]["needs_review"] is False
    assert confirmed["items"][0]["suggested_product_id"] == str(rice.id)

    saved = ShopPrice.objects.get()
    assert str(saved.shop_id) == shop_id
    assert saved.product_id == rice.id
    assert float(saved.price_npr) == RICE_PRICE_NPR
    assert saved.source_type == "merchant_voice"
    assert saved.submitted_by is None  # internal demo submitter maps to NULL
    history = PriceHistory.objects.get()
    assert history.product_id == rice.id
    assert float(history.price_npr) == RICE_PRICE_NPR
    assert history.source_type == "merchant_voice"

    row.refresh_from_db()
    assert row.status == JobStatus.completed.value
    assert row.committed_at is not None
    assert row.completed_at is not None
    # Demo submitter never gets a trust bump; its placeholder row stays at 10.
    demo_user = User.objects.get(phone_number=DEMO_USER_PHONE)
    assert demo_user.trust_score == 10
    assert str(row.user_id) == str(demo_user.id)


def test_job_persists_and_is_confirmable_from_a_fresh_manager_query(client) -> None:
    """Simulates a second Gunicorn worker: no in-memory state is involved."""
    rice = make_product("Jeera Masino Rice", aliases=[])
    job_id, _ = create_job(client, transcript())

    fresh = IngestionJob.objects.filter(pk=job_id).first()
    assert fresh is not None
    assert [item.raw_name for item in items_from_job(fresh)] == [
        "call [PHONE_REDACTED] चामल"
    ]

    # A fresh confirm call only knows the job id; it loads the job from the DB.
    committed = confirm_job(job_id, [ConfirmResolution(0, str(rice.id))])
    assert committed.status == JobStatus.completed.value
    assert committed.committed_at is not None
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1


def test_auto_matched_job_still_needs_confirm_and_commits_once(client) -> None:
    rice = make_product(
        "Rice", name_ne=None, aliases=[], unit_value="1.000", unit_type="kg"
    )
    other = make_product("Oil", name_ne=None, aliases=[])
    job_id, _ = create_job(
        client, transcript(normalized="Rice 1.0 kg", raw_name="Rice")
    )

    job = get_job(job_id)
    assert job.status == JobStatus.needs_review.value
    assert job.committed_at is None
    stored = items_from_job(job)[0]
    assert stored.suggested_product_id == str(rice.id)
    assert stored.needs_review is False
    assert stored.similarity == 1.0
    assert stored.confidence == 1.0
    assert ShopPrice.objects.count() == 0  # extraction never writes prices

    # Pre-resolved items commit with an empty resolutions list.
    confirm = client.post(_confirm_url(job_id), {"resolutions": []}, format="json")
    assert confirm.status_code == 200
    body = success_data(confirm)
    assert body["status"] == "completed"
    assert body["items"][0]["needs_review"] is False
    assert body["items"][0]["suggested_product_id"] == str(rice.id)
    saved = ShopPrice.objects.get()
    assert saved.product_id == rice.id
    assert float(saved.price_npr) == RICE_PRICE_NPR
    assert PriceHistory.objects.count() == 1
    job.refresh_from_db()
    committed_at = job.committed_at
    assert committed_at is not None
    assert job.completed_at is not None

    # Replay (even with a different resolution) returns the job unchanged.
    replay = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(other.id)}]},
        format="json",
    )
    assert replay.status_code == 200
    replay_data = success_data(replay)
    assert replay_data["status"] == "completed"
    assert replay_data["items"][0]["suggested_product_id"] == str(rice.id)
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1
    assert ShopPrice.objects.get().product_id == rice.id
    job.refresh_from_db()
    assert job.committed_at == committed_at


def test_empty_or_broken_extraction_fails_without_committable_items(client) -> None:
    bad_payloads = (
        b"[]",
        b"not-json",
        b"",
        json.dumps([{"raw_name": "x"}]).encode(),
        json.dumps([{"raw_name": "x", "price_npr": 0}]).encode(),
        json.dumps([{"raw_name": "x", "price_npr": 5, "qty": 0}]).encode(),
        json.dumps([{"raw_name": 7, "price_npr": 5}]).encode(),
    )
    for payload in bad_payloads:
        job_id, _ = create_job(client, payload)
        job = get_job(job_id)
        assert job.status == JobStatus.failed.value, payload
        assert job.error_message
        assert job.raw_extracted_json == []
        confirm = client.post(_confirm_url(job_id), {"resolutions": []}, format="json")
        assert confirm.status_code == 422
    assert ShopPrice.objects.count() == 0


def test_brand_is_redacted_in_persisted_items(client) -> None:
    payload = transcript(raw_name="Surya Rice", brand="Surya 9841234567")
    job_id, _ = create_job(client, payload)
    job = get_job(job_id)
    assert job.raw_extracted_json[0]["brand"] == "Surya [PHONE_REDACTED]"


def test_upload_types_are_strict_outside_dev_mode(client, settings) -> None:
    settings.ALLOW_INSECURE_DEV = False
    json_upload = upload_voice(client, transcript())
    assert json_upload.status_code == 415
    assert error_data(json_upload)["code"] == "unsupported_media_type"

    audio_upload = upload_voice(
        client, b"not-json", content_type="audio/webm", name="note.webm"
    )
    assert audio_upload.status_code == 202  # allowed MIME; extraction then fails
    assert get_job(success_data(audio_upload)["job_id"]).status == JobStatus.failed.value

    image_upload = upload_image(client, b"not-json", content_type="image/jpeg")
    assert image_upload.status_code == 202
    assert get_job(success_data(image_upload)["job_id"]).status == JobStatus.failed.value

    pdf_upload = upload_image(client, b"x", content_type="application/pdf", name="doc.pdf")
    assert pdf_upload.status_code == 415

    # The local-only escape hatch accepts JSON fake uploads.
    settings.ALLOW_INSECURE_DEV = True
    assert upload_voice(client, transcript()).status_code == 202


def test_upload_size_limit_returns_413(client, settings) -> None:
    settings.MAX_UPLOAD_BYTES = 16
    response = upload_voice(client, b"x" * 100)
    assert response.status_code == 413
    assert error_data(response)["code"] == "payload_too_large"
    assert ShopPrice.objects.count() == 0


def test_unknown_shop_id_is_rejected_with_422(client) -> None:
    from catalog.ids import new_uuid

    missing_shop = str(new_uuid())
    response = upload_voice(client, transcript(), shop_id=missing_shop)
    assert response.status_code == 422
    error = error_data(response)
    assert error["code"] == "validation_failed"
    assert {"field": "shop_id", "reason": "shop not found"} in error["details"]

    image_response = upload_image(
        client, b"x", content_type="image/jpeg", shop_id=missing_shop
    )
    assert image_response.status_code == 422
    assert error_data(image_response)["details"][0]["field"] == "shop_id"


def test_confirm_rejects_wrong_state_and_out_of_range_index(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    valid = {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]}

    job = get_job(job_id)
    job.status = JobStatus.pending.value
    job.save(update_fields=["status"])
    pending = client.post(_confirm_url(job_id), valid, format="json")
    assert pending.status_code == 422
    assert error_data(pending)["code"] == "validation_failed"

    job.status = JobStatus.failed.value
    job.save(update_fields=["status"])
    failed = client.post(_confirm_url(job_id), valid, format="json")
    assert failed.status_code == 422

    job.status = JobStatus.needs_review.value
    job.save(update_fields=["status"])
    out_of_range = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 1, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert out_of_range.status_code == 422
    assert ShopPrice.objects.count() == 0

    negative = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": -1, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert negative.status_code == 422
    assert ShopPrice.objects.count() == 0

    # Missing a resolution for a still-unresolved item is also a 422.
    unresolved = client.post(_confirm_url(job_id), {"resolutions": []}, format="json")
    assert unresolved.status_code == 422
    assert ShopPrice.objects.count() == 0

    job = get_job(job_id)
    job.raw_extracted_json[0]["price_npr"] = 0
    job.save(update_fields=["raw_extracted_json"])
    bad_price = client.post(_confirm_url(job_id), valid, format="json")
    assert bad_price.status_code == 422
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0
    job.refresh_from_db()
    assert job.committed_at is None
    assert job.status == JobStatus.needs_review.value


def test_confirm_lock_recheck_returns_committed_row_without_writes(
    client, monkeypatch
) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    first = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert first.status_code == 200
    committed = get_job(job_id)
    assert committed.committed_at is not None
    history_count = PriceHistory.objects.count()
    price_count = ShopPrice.objects.count()

    writes = {"bulk": 0, "bump": 0}
    original_bulk = ShopPriceQuerySet.bulk_upsert_with_history
    original_bump = UserQuerySet.bump_trust

    def spy_bulk(self, entries):
        writes["bulk"] += 1
        return original_bulk(self, entries)

    def spy_bump(self, user_id):
        writes["bump"] += 1
        return original_bump(self, user_id)

    monkeypatch.setattr(ShopPriceQuerySet, "bulk_upsert_with_history", spy_bulk)
    monkeypatch.setattr(UserQuerySet, "bump_trust", spy_bump)
    # Simulate the locked-row fetch in another worker returning the committed row.
    monkeypatch.setattr(
        "services.ingest._lock_job_for_confirm",
        lambda write_db, job_uuid: committed,
    )

    result = confirm_job(job_id, [ConfirmResolution(0, str(rice.id))])

    assert result.committed_at == committed.committed_at
    assert writes == {"bulk": 0, "bump": 0}
    assert PriceHistory.objects.count() == history_count
    assert ShopPrice.objects.count() == price_count


def test_stale_snapshot_replay_does_not_double_commit(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    user = make_user("9800000088", role="shopper", trust_score=10)
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    job = get_job(job_id)
    job.user_id = user.id
    job.save(update_fields=["user"])

    # A second worker holding a pre-commit snapshot (committed_at is still None).
    stale_snapshot = IngestionJob.objects.get(pk=job_id)
    assert stale_snapshot.committed_at is None
    assert stale_snapshot.status == JobStatus.needs_review.value

    first = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert first.status_code == 200
    committed = IngestionJob.objects.get(pk=job_id)
    assert committed.committed_at is not None
    history_count = PriceHistory.objects.count()
    price_snapshot = {
        row.id: (row.price_npr, row.source_type, row.shop_id)
        for row in ShopPrice.objects.all()
    }
    user.refresh_from_db()
    assert user.trust_score == 11

    # Replay from the stale snapshot's perspective: confirm re-reads the locked
    # row, sees committed_at, and returns unchanged with zero new writes.
    assert stale_snapshot.committed_at is None
    replay = confirm_job(job_id, [ConfirmResolution(0, str(rice.id))])

    assert replay.committed_at == committed.committed_at
    assert PriceHistory.objects.count() == history_count == 1
    assert {
        row.id: (row.price_npr, row.source_type, row.shop_id)
        for row in ShopPrice.objects.all()
    } == price_snapshot
    user.refresh_from_db()
    assert user.trust_score == 11
    assert IngestionJob.objects.get(pk=job_id).committed_at == committed.committed_at


def test_guarded_update_loser_path_returns_committed_job_and_rolls_back(
    client, monkeypatch
) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    user = make_user("9800000099", role="shopper", trust_score=10)
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    job = get_job(job_id)
    job.user_id = user.id
    job.save(update_fields=["user"])
    stale_snapshot = IngestionJob.objects.get(pk=job_id)
    assert stale_snapshot.committed_at is None

    first = confirm_job(job_id, [ConfirmResolution(0, str(rice.id))])
    assert PriceHistory.objects.count() == 1
    user.refresh_from_db()
    assert user.trust_score == 11
    price_row = ShopPrice.objects.get()

    # Force the locked-row read to return the stale pre-commit snapshot, as a
    # backend without row locks could let a second transaction past the check.
    # The guarded UPDATE (... WHERE committed_at IS NULL) matches 0 rows; the
    # loser re-fetches the committed row, rolls back its duplicate writes and
    # returns that committed job unchanged (200 replay).
    monkeypatch.setattr(
        "services.ingest._lock_job_for_confirm",
        lambda write_db, job_uuid: stale_snapshot,
    )
    result = confirm_job(job_id, [ConfirmResolution(0, str(rice.id))])

    assert result.pk == first.pk
    assert result.committed_at == first.committed_at
    assert result.status == JobStatus.completed.value
    assert PriceHistory.objects.count() == 1
    assert ShopPrice.objects.count() == 1
    price_row.refresh_from_db()
    assert price_row.price_npr == ShopPrice.objects.get().price_npr
    user.refresh_from_db()
    assert user.trust_score == 11
    committed = IngestionJob.objects.get(pk=job_id)
    assert committed.status == JobStatus.completed.value
    assert committed.committed_at == first.committed_at
    assert stale_snapshot.committed_at is None


def test_guarded_update_without_committed_row_raises_and_rolls_back(
    client, monkeypatch
) -> None:
    from types import SimpleNamespace

    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    real = get_job(job_id)
    fake_pk = new_uuid()
    fake_job = SimpleNamespace(
        pk=fake_pk,
        committed_at=None,
        status=JobStatus.needs_review.value,
        shop_id=real.shop_id,
        user_id=real.user_id,
        input_type="voice",
        raw_extracted_json=[
            {
                "raw_name": "Rice",
                "normalized_name": "Rice",
                "brand": None,
                "unit_value": None,
                "unit_type": None,
                "qty": 1.0,
                "price_npr": 10.0,
                "suggested_product_id": str(rice.id),
                "similarity": 1.0,
                "confidence": 1.0,
                "needs_review": False,
            }
        ],
    )
    monkeypatch.setattr(
        "services.ingest._lock_job_for_confirm",
        lambda write_db, job_uuid: fake_job,
    )

    # Guarded update matches 0 rows and the row is not committed -> raise and
    # roll back this attempt's price/history/trust writes.
    with pytest.raises(RuntimeError, match="matched no rows"):
        confirm_job(str(fake_pk), [])

    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0
    assert get_job(job_id).committed_at is None


def test_confirm_unknown_canonical_product_id_returns_422_without_writes(client) -> None:
    shop = make_shop("Ingest Shop")
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    unknown_product = str(new_uuid())

    response = client.post(
        _confirm_url(job_id),
        {
            "resolutions": [
                {"item_index": 0, "canonical_product_id": unknown_product}
            ]
        },
        format="json",
    )

    assert response.status_code == 422
    error = error_data(response)
    assert error["code"] == "validation_failed"
    assert {"field": "canonical_product_id", "reason": "product not found"} in error[
        "details"
    ]
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0
    job = get_job(job_id)
    assert job.status == JobStatus.needs_review.value
    assert job.committed_at is None


def test_confirm_requires_shop_id(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    response = upload_voice(client, transcript())  # no shop_id submitted
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    assert get_job(job_id).shop_id is None

    confirm = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert confirm.status_code == 422
    error = error_data(confirm)
    assert error["code"] == "validation_failed"
    assert "shop_id" in error["message"]
    assert ShopPrice.objects.count() == 0


def test_confirm_with_payload_shop_id_commits_shopless_job(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Chosen Shop")
    response = upload_voice(client, transcript())  # no shop_id submitted
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    assert get_job(job_id).shop_id is None

    confirm = client.post(
        _confirm_url(job_id),
        {
            "resolutions": [
                {"item_index": 0, "canonical_product_id": str(rice.id)}
            ],
            "shop_id": str(shop.id),
        },
        format="json",
    )
    assert confirm.status_code == 200
    assert success_data(confirm)["status"] == "completed"
    saved = ShopPrice.objects.get()
    assert saved.shop_id == shop.id
    job = get_job(job_id)
    assert job.shop_id == shop.id
    assert job.committed_at is not None


def test_confirm_payload_shop_id_validation(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop_a = make_shop("Shop A")
    shop_b = make_shop("Shop B", 27.672, 85.322)

    # Job without shop + unknown payload shop_id -> field-level 422.
    response = upload_voice(client, transcript())
    job_no_shop = success_data(response)["job_id"]
    unknown = client.post(
        _confirm_url(job_no_shop),
        {
            "resolutions": [
                {"item_index": 0, "canonical_product_id": str(rice.id)}
            ],
            "shop_id": str(new_uuid()),
        },
        format="json",
    )
    assert unknown.status_code == 422
    error = error_data(unknown)
    assert error["code"] == "validation_failed"
    assert {"field": "shop_id", "reason": "shop not found"} in error["details"]
    assert ShopPrice.objects.count() == 0

    # Job with shop A + mismatching payload shop B -> 422, nothing written.
    job_id, _ = create_job(client, transcript(), shop_id=str(shop_a.id))
    mismatch = client.post(
        _confirm_url(job_id),
        {
            "resolutions": [
                {"item_index": 0, "canonical_product_id": str(rice.id)}
            ],
            "shop_id": str(shop_b.id),
        },
        format="json",
    )
    assert mismatch.status_code == 422
    assert error_data(mismatch)["code"] == "validation_failed"
    assert "does not match" in error_data(mismatch)["message"]
    assert ShopPrice.objects.count() == 0
    assert get_job(job_id).committed_at is None

    # Job with shop A + matching payload shop A -> ignored, commits for shop A.
    matched = client.post(
        _confirm_url(job_id),
        {
            "resolutions": [
                {"item_index": 0, "canonical_product_id": str(rice.id)}
            ],
            "shop_id": str(shop_a.id),
        },
        format="json",
    )
    assert matched.status_code == 200
    assert ShopPrice.objects.get().shop_id == shop_a.id


def test_confirm_completed_job_is_a_noop_and_empty_job_never_bumps_trust(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    resolution = {"item_index": 0, "canonical_product_id": str(rice.id)}
    user = make_user("9800000011")

    completed_id, _ = create_job(client, transcript())
    completed_job = get_job(completed_id)
    completed_job.status = JobStatus.completed.value
    completed_job.committed_at = timezone.now()
    completed_job.save(update_fields=["status", "committed_at"])
    replay = client.post(
        _confirm_url(completed_id), {"resolutions": [resolution]}, format="json"
    )
    assert replay.status_code == 200
    assert success_data(replay)["status"] == "completed"
    assert ShopPrice.objects.count() == 0

    empty_id, _ = create_job(client, transcript())
    empty_job = get_job(empty_id)
    empty_job.user_id = user.id
    empty_job.raw_extracted_json = []
    empty_job.status = JobStatus.needs_review.value
    empty_job.save(update_fields=["user", "raw_extracted_json", "status"])
    empty = client.post(_confirm_url(empty_id), {"resolutions": []}, format="json")
    assert empty.status_code == 422
    user.refresh_from_db()
    assert user.trust_score == 10
    assert ShopPrice.objects.count() == 0


def test_confirm_twice_keeps_one_set_of_prices(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    body = {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]}
    assert client.post(_confirm_url(job_id), body, format="json").status_code == 200
    first = get_job(job_id)
    assert client.post(_confirm_url(job_id), body, format="json").status_code == 200
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1
    second = get_job(job_id)
    assert second.committed_at == first.committed_at


def test_confirm_by_real_user_sets_submitter_and_bumps_trust(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    user = make_user("9800000022", role="shopper", trust_score=10)
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    job = get_job(job_id)
    job.user_id = user.id
    job.save(update_fields=["user"])

    confirm = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert confirm.status_code == 200
    saved = ShopPrice.objects.get()
    assert saved.submitted_by_id == user.id
    assert PriceHistory.objects.get().submitted_by_id == user.id
    user.refresh_from_db()
    assert user.trust_score == 11


def test_confirm_is_atomic_across_prices_history_and_trust(client, monkeypatch) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    user = make_user("9800000033", role="shopper", trust_score=10)
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    job = get_job(job_id)
    job.user_id = user.id
    job.save(update_fields=["user"])

    def boom(self, user_id):
        raise RuntimeError("trust bump failed")

    monkeypatch.setattr(UserQuerySet, "bump_trust", boom)
    with pytest.raises(RuntimeError):
        confirm_job(job_id, [ConfirmResolution(0, str(rice.id))])

    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0
    user.refresh_from_db()
    assert user.trust_score == 10
    job.refresh_from_db()
    assert job.status == JobStatus.needs_review.value
    assert job.committed_at is None


@pytest.mark.parametrize(
    ("endpoint", "input_type", "expected_source"),
    [
        ("voice", None, "merchant_voice"),
        ("image", "receipt_photo", "crowd_receipt"),
        ("image", "shelf_photo", "merchant_ocr"),
        ("image", "shopping_list_photo", "crowd_manual"),
    ],
)
def test_confirm_source_type_follows_input_type(
    client, endpoint: str, input_type: str | None, expected_source: str
) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    if endpoint == "voice":
        response = upload_voice(client, transcript(), shop_id=str(shop.id))
    else:
        response = upload_image(
            client, transcript(), input_type=input_type, shop_id=str(shop.id)
        )
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    confirm = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert confirm.status_code == 200
    assert success_data(confirm)["status"] == "completed"
    assert ShopPrice.objects.count() == 1
    assert ShopPrice.objects.get().source_type == expected_source


def test_image_input_type_defaults_to_receipt_photo(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    response = upload_image(client, transcript(), shop_id=str(shop.id))
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    assert get_job(job_id).input_type == "receipt_photo"
    assert (
        client.post(
            _confirm_url(job_id),
            {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
            format="json",
        ).status_code
        == 200
    )
    assert ShopPrice.objects.get().source_type == "crowd_receipt"


def test_image_input_type_rejects_non_photo_values(client) -> None:
    response = upload_image(client, transcript(), input_type="voice")
    assert response.status_code == 422
    assert error_data(response)["code"] == "validation_failed"


def test_confirm_requires_admin_token_outside_dev_mode(client, settings) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    body = {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]}

    settings.ALLOW_INSECURE_DEV = False
    settings.ADMIN_TOKEN = ""
    denied = client.post(_confirm_url(job_id), body, format="json")
    assert denied.status_code == 503
    assert error_data(denied)["code"] == "service_unavailable"

    settings.ADMIN_TOKEN = "secret"
    wrong = client.post(
        _confirm_url(job_id), body, format="json", headers={"X-Admin-Token": "wrong"}
    )
    assert wrong.status_code == 403
    assert error_data(wrong)["code"] == "forbidden"

    ok = client.post(
        _confirm_url(job_id), body, format="json", headers={"X-Admin-Token": "secret"}
    )
    assert ok.status_code == 200


def test_unknown_job_is_404_and_wrong_upload_type_is_415(client) -> None:
    response = client.get("/api/v1/ingest/jobs/missing")
    assert response.status_code == 404
    assert error_data(response)["code"] == "not_found"

    confirm = client.post(
        "/api/v1/ingest/jobs/missing/confirm", {"resolutions": []}, format="json"
    )
    assert confirm.status_code == 404
    assert error_data(confirm)["code"] == "not_found"

    wrong = upload_voice(client, b"text", content_type="text/plain", name="bad.txt")
    assert wrong.status_code == 415
