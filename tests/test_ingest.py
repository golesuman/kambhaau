"""Ingestion upload, redaction, inline processing and 1-tap confirmation."""

from __future__ import annotations

import json
import os

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from api import views as api_views
from catalog.managers import UserQuerySet
from catalog.models import PriceHistory, ShopPrice, User
from services.ingest import ConfirmResolution, confirm_job
from services.job_store import JobStatus, get_job
from tests.conftest import make_product, make_shop, make_user

pytestmark = pytest.mark.django_db

RICE_PRICE_NPR = 125.5
RICE_UNIT_VALUE = 1.0


def transcript(
    price_npr: float = RICE_PRICE_NPR,
    *,
    normalized: str = "Jeera Masino Rice 1 kg",
    raw_name: str = "call 9841234567 चामल",
) -> bytes:
    return json.dumps(
        [
            {
                "raw_name": raw_name,
                "normalized_name": normalized,
                "qty": 2,
                "brand": None,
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
    assert response.json()["status"] == "pending"
    return response.json()["job_id"], shop_id


def _confirm_url(job_id: str) -> str:
    return f"/api/v1/ingest/jobs/{job_id}/confirm"


def test_voice_job_extracts_redacts_and_confirms(client, monkeypatch) -> None:
    created_paths: list[str] = []
    real_write = api_views._write_temp_file

    def spy(payload: bytes) -> str:
        path = real_write(payload)
        created_paths.append(path)
        return path

    monkeypatch.setattr(api_views, "_write_temp_file", spy)

    rice = make_product("Jeera Masino Rice", aliases=[])
    job_id, shop_id = create_job(client, transcript())

    assert created_paths and not os.path.exists(created_paths[0])  # raw upload purged

    job_response = client.get(f"/api/v1/ingest/jobs/{job_id}")
    assert job_response.status_code == 200
    payload = job_response.json()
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
    assert get_job(job_id).temp_path is None

    confirm = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert confirm.status_code == 200
    confirmed = confirm.json()
    assert confirmed["status"] == "completed"
    assert confirmed["items"][0]["needs_review"] is False
    assert confirmed["items"][0]["suggested_product_id"] == str(rice.id)

    saved = ShopPrice.objects.get()
    assert str(saved.shop_id) == shop_id
    assert saved.product_id == rice.id
    assert float(saved.price_npr) == RICE_PRICE_NPR
    assert saved.source_type == "merchant_voice"
    assert saved.submitted_by is None  # placeholder demo user is not a real FK
    history = PriceHistory.objects.get()
    assert history.product_id == rice.id
    assert float(history.price_npr) == RICE_PRICE_NPR
    assert history.source_type == "merchant_voice"
    # Demo placeholder user never gets a trust bump (no users row exists).
    assert User.objects.count() == 0


def test_auto_match_marks_job_completed_and_confirm_is_idempotent(client) -> None:
    rice = make_product(
        "Rice", name_ne=None, aliases=[], unit_value="1.000", unit_type="kg"
    )
    job_id, _ = create_job(
        client, transcript(normalized="Rice 1.0 kg", raw_name="Rice")
    )

    job = get_job(job_id)
    assert job.status == JobStatus.completed
    item = job.items[0]
    assert item.suggested_product_id == str(rice.id)
    assert item.needs_review is False
    assert item.similarity == 1.0
    assert item.confidence == 1.0

    # Preserved upstream semantics: a job needing no review is already
    # "completed", so confirmation is an idempotent no-op (no prices written).
    replay = client.post(_confirm_url(job_id), {"resolutions": []}, format="json")
    assert replay.status_code == 200
    assert replay.json()["status"] == "completed"
    assert ShopPrice.objects.count() == 0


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
        assert job.status == JobStatus.failed, payload
        assert job.error_message
        assert job.items == []
        confirm = client.post(_confirm_url(job_id), {"resolutions": []}, format="json")
        assert confirm.status_code == 422
    assert ShopPrice.objects.count() == 0


def test_upload_types_are_strict_outside_dev_mode(client, settings) -> None:
    settings.ALLOW_INSECURE_DEV = False
    json_upload = upload_voice(client, transcript())
    assert json_upload.status_code == 415
    assert json_upload.json()["error"]["code"] == "unsupported_media_type"

    audio_upload = upload_voice(
        client, b"not-json", content_type="audio/webm", name="note.webm"
    )
    assert audio_upload.status_code == 202  # allowed MIME; extraction then fails
    assert get_job(audio_upload.json()["job_id"]).status == JobStatus.failed

    image_upload = upload_image(client, b"not-json", content_type="image/jpeg")
    assert image_upload.status_code == 202
    assert get_job(image_upload.json()["job_id"]).status == JobStatus.failed

    pdf_upload = upload_image(client, b"x", content_type="application/pdf", name="doc.pdf")
    assert pdf_upload.status_code == 415

    # The local-only escape hatch accepts JSON fake uploads.
    settings.ALLOW_INSECURE_DEV = True
    assert upload_voice(client, transcript()).status_code == 202


def test_upload_size_limit_returns_413(client, settings) -> None:
    settings.MAX_UPLOAD_BYTES = 16
    response = upload_voice(client, b"x" * 100)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "payload_too_large"
    assert ShopPrice.objects.count() == 0


def test_confirm_rejects_wrong_state_and_out_of_range_index(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    valid = {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]}

    job = get_job(job_id)
    job.status = JobStatus.pending
    pending = client.post(_confirm_url(job_id), valid, format="json")
    assert pending.status_code == 422
    assert pending.json()["error"]["code"] == "validation_failed"

    job.status = JobStatus.failed
    failed = client.post(_confirm_url(job_id), valid, format="json")
    assert failed.status_code == 422

    job.status = JobStatus.needs_review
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

    job.items[0].price_npr = 0
    bad_price = client.post(_confirm_url(job_id), valid, format="json")
    assert bad_price.status_code == 422
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0


def test_confirm_completed_job_is_a_noop_and_empty_job_never_bumps_trust(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    resolution = {"item_index": 0, "canonical_product_id": str(rice.id)}
    user = make_user("9800000011")

    completed_id, _ = create_job(client, transcript())
    get_job(completed_id).status = JobStatus.completed
    replay = client.post(
        _confirm_url(completed_id), {"resolutions": [resolution]}, format="json"
    )
    assert replay.status_code == 200
    assert replay.json()["status"] == "completed"
    assert ShopPrice.objects.count() == 0

    empty_id, _ = create_job(client, transcript())
    empty_job = get_job(empty_id)
    empty_job.user_id = str(user.id)
    empty_job.items = []
    empty_job.status = JobStatus.needs_review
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
    assert client.post(_confirm_url(job_id), body, format="json").status_code == 200
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1


def test_confirm_by_real_user_sets_submitter_and_bumps_trust(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    user = make_user("9800000022", role="shopper", trust_score=10)
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    get_job(job_id).user_id = str(user.id)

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
    job.user_id = str(user.id)

    def boom(self, user_id):
        raise RuntimeError("trust bump failed")

    monkeypatch.setattr(UserQuerySet, "bump_trust", boom)
    with pytest.raises(RuntimeError):
        confirm_job(job_id, [ConfirmResolution(0, str(rice.id))])

    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0
    user.refresh_from_db()
    assert user.trust_score == 10
    assert job.status == JobStatus.needs_review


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
    job_id = response.json()["job_id"]
    confirm = client.post(
        _confirm_url(job_id),
        {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]},
        format="json",
    )
    assert confirm.status_code == 200
    assert ShopPrice.objects.count() == 1
    assert ShopPrice.objects.get().source_type == expected_source


def test_image_input_type_defaults_to_receipt_photo(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    response = upload_image(client, transcript(), shop_id=str(shop.id))
    assert response.status_code == 202
    job_id = response.json()["job_id"]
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
    assert response.json()["error"]["code"] == "validation_failed"


def test_confirm_requires_admin_token_outside_dev_mode(client, settings) -> None:
    rice = make_product("Jeera Masino Rice", aliases=[])
    shop = make_shop("Ingest Shop")
    job_id, _ = create_job(client, transcript(), shop_id=str(shop.id))
    body = {"resolutions": [{"item_index": 0, "canonical_product_id": str(rice.id)}]}

    settings.ALLOW_INSECURE_DEV = False
    settings.ADMIN_TOKEN = ""
    denied = client.post(_confirm_url(job_id), body, format="json")
    assert denied.status_code == 503
    assert denied.json()["error"]["code"] == "service_unavailable"

    settings.ADMIN_TOKEN = "secret"
    wrong = client.post(
        _confirm_url(job_id), body, format="json", headers={"X-Admin-Token": "wrong"}
    )
    assert wrong.status_code == 403
    assert wrong.json()["error"]["code"] == "forbidden"

    ok = client.post(
        _confirm_url(job_id), body, format="json", headers={"X-Admin-Token": "secret"}
    )
    assert ok.status_code == 200


def test_unknown_job_is_404_and_wrong_upload_type_is_415(client) -> None:
    response = client.get("/api/v1/ingest/jobs/missing")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"

    confirm = client.post(
        "/api/v1/ingest/jobs/missing/confirm", {"resolutions": []}, format="json"
    )
    assert confirm.status_code == 404
    assert confirm.json()["error"]["code"] == "not_found"

    wrong = upload_voice(client, b"text", content_type="text/plain", name="bad.txt")
    assert wrong.status_code == 415
