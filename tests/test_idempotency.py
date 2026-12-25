"""Idempotency-Key replay layer on write endpoints (SQLite, no broker/network)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from api.serializers import ManualPriceEntrySerializer
from catalog.ids import new_uuid
from catalog.models import (
    IngestionJob,
    PriceHistory,
    Shop,
    ShopPrice,
    User,
)
from idempotency.enums import IdempotencyClaimOutcome, IdempotencyStatus
from idempotency.mixins import request_fingerprint
from idempotency.models import IdempotencyRecord
from outbox.models import OutboxEvent
from services.tasks import purge_idempotency_task
from tests.conftest import (
    envelope,
    error_data,
    make_price,
    make_product,
    make_shop,
    make_user,
    success_data,
)
from tests.test_ingest import transcript, upload_voice

pytestmark = pytest.mark.django_db

PRICES_URL = "/api/v1/prices/manual"
SHOPS_URL = "/api/v1/shops"
KEY_HEADER = "Idempotency-Key"
REPLAY_HEADER = "Idempotency-Replayed"


def _price_body(shop: Shop, product, price_npr: float = 125.5, **extra) -> list[dict]:
    entry = {
        "shop_id": str(shop.id),
        "product_id": str(product.id),
        "price_npr": price_npr,
        "source_type": "merchant_manual",
    }
    entry.update(extra)
    return [entry]


def _shop_body(**overrides) -> dict:
    body = {
        "name": "Idem Kirana",
        "ward_or_area": "Lalitpur",
        "lat": 27.67,
        "lng": 85.32,
    }
    body.update(overrides)
    return body


def _post_prices(client, body, key: str | None = None, **extra):
    headers = dict(extra.pop("headers", {}))
    if key is not None:
        headers[KEY_HEADER] = key
    return client.post(PRICES_URL, body, format="json", headers=headers, **extra)


def _post_shop(client, body, key: str | None = None, **extra):
    headers = dict(extra.pop("headers", {}))
    if key is not None:
        headers[KEY_HEADER] = key
    return client.post(SHOPS_URL, body, format="json", headers=headers, **extra)


def _validated_price_payload(body: list[dict]):
    serializer = ManualPriceEntrySerializer(data=body, many=True)
    assert serializer.is_valid(), serializer.errors
    return serializer.validated_data


def _record_for(scope: str, key: str) -> IdempotencyRecord:
    return IdempotencyRecord.objects.get(scope=scope, key=key)


# --- prices.manual ----------------------------------------------------------
def test_manual_prices_replays_same_response_and_applies_side_effects_once(client) -> None:
    shop = make_shop("Idem Shop")
    product = make_product("Idem Rice", name_ne=None, aliases=[])
    body = _price_body(shop, product)

    first = _post_prices(client, body, key="price-key-1")
    assert first.status_code == 200
    first_envelope = envelope(first)
    first_body = first_envelope["data"]
    assert set(first_envelope) == {"success", "data", "error", "meta"}
    assert first_envelope["success"] is True and first_envelope["meta"] == {}
    assert first_body["updated"] == 1
    assert REPLAY_HEADER not in first
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1
    record = _record_for("prices.manual", "price-key-1")
    assert record.status == "completed"
    assert record.response_status == 200
    assert record.response_body == first_envelope  # full envelope is stored
    assert len(record.request_hash) == 64
    assert record.expires_at > timezone.now()
    original_hash = record.request_hash

    replay = _post_prices(client, body, key="price-key-1")
    assert replay.status_code == 200
    assert replay[REPLAY_HEADER] == "true"
    assert envelope(replay) == first_envelope
    assert replay.content == first.content  # byte-equivalent envelope
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1
    assert IdempotencyRecord.objects.count() == 1
    record.refresh_from_db()
    assert record.request_hash == original_hash

    conflict = _post_prices(client, _price_body(shop, product, 999.0), key="price-key-1")
    assert conflict.status_code == 409
    error = error_data(conflict)
    assert error["code"] == "idempotency_conflict"
    assert error["message"] == (
        "Idempotency-Key was reused with a different request payload"
    )
    assert error["details"] == []
    assert ShopPrice.objects.get().price_npr != 999
    assert PriceHistory.objects.count() == 1
    record.refresh_from_db()
    assert record.request_hash == original_hash
    assert record.response_status == 200
    assert record.response_body == first_envelope


def test_manual_prices_without_header_behaves_as_before(client) -> None:
    shop = make_shop("No Header Shop")
    product = make_product("No Header Rice", name_ne=None, aliases=[])
    body = _price_body(shop, product, 100.0)

    first = _post_prices(client, body)
    assert first.status_code == 200
    second = _post_prices(client, _price_body(shop, product, 110.0))
    assert second.status_code == 200
    # Without the header every request executes: price updated + history appended.
    assert ShopPrice.objects.get().price_npr == 110
    assert PriceHistory.objects.count() == 2
    assert IdempotencyRecord.objects.count() == 0


def test_same_key_is_scoped_per_operation(client) -> None:
    shop = make_shop("Scope Shop")
    product = make_product("Scope Rice", name_ne=None, aliases=[])
    price_body = _price_body(shop, product)
    shop_body = _shop_body(name="Scope New Shop")

    # Prime both operations with different keys first, then reuse one key across
    # scopes: each scope has its own row and cannot conflict with the other.
    assert _post_prices(client, price_body, key="shared-key").status_code == 200
    assert _post_shop(client, shop_body, key="shared-key").status_code == 201
    assert IdempotencyRecord.objects.filter(key="shared-key").count() == 2
    assert set(
        IdempotencyRecord.objects.filter(key="shared-key").values_list(
            "scope", flat=True
        )
    ) == {"prices.manual", "shops.create"}
    assert ShopPrice.objects.count() == 1
    assert Shop.objects.filter(name="Scope New Shop").count() == 1

    # Replays are also independent per scope.
    price_replay = _post_prices(client, price_body, key="shared-key")
    shop_replay = _post_shop(client, shop_body, key="shared-key")
    assert price_replay[REPLAY_HEADER] == "true"
    assert shop_replay[REPLAY_HEADER] == "true"
    assert PriceHistory.objects.count() == 1
    assert Shop.objects.filter(name="Scope New Shop").count() == 1


# --- shops.create -----------------------------------------------------------
def test_shop_create_replay_creates_one_shop_and_one_outbox_event(client) -> None:
    body = _shop_body(name="Replay Kirana")

    first = _post_shop(client, body, key="shop-key-1")
    assert first.status_code == 201
    first_envelope = envelope(first)
    assert REPLAY_HEADER not in first
    assert Shop.objects.count() == 1
    assert OutboxEvent.objects.count() == 1
    event = OutboxEvent.objects.get()
    assert event.event_type == "shop.registered"
    assert event.published_at is not None
    record = _record_for("shops.create", "shop-key-1")
    assert record.status == "completed"
    assert record.response_status == 201
    assert record.response_body == first_envelope

    replay = _post_shop(client, body, key="shop-key-1")
    assert replay.status_code == 201
    assert replay[REPLAY_HEADER] == "true"
    assert envelope(replay) == first_envelope
    assert replay.content == first.content
    assert Shop.objects.count() == 1
    assert OutboxEvent.objects.count() == 1  # no duplicate domain event

    conflict = _post_shop(client, _shop_body(name="Other Kirana"), key="shop-key-1")
    assert conflict.status_code == 409
    assert error_data(conflict)["code"] == "idempotency_conflict"
    assert Shop.objects.count() == 1
    assert OutboxEvent.objects.count() == 1


# --- ingest.confirm ---------------------------------------------------------
def _needs_review_job(client, *, user: User | None = None):
    rice = make_product("Confirm Idem Rice", name_ne=None, aliases=[])
    shop = make_shop("Confirm Idem Shop")
    response = upload_voice(client, transcript(), shop_id=str(shop.id))
    assert response.status_code == 202
    job_id = success_data(response)["job_id"]
    if user is not None:
        IngestionJob.objects.filter(pk=job_id).update(user=user)
    body = {
        "resolutions": [
            {"item_index": 0, "canonical_product_id": str(rice.id)}
        ]
    }
    return job_id, body, rice, shop


def test_confirm_replay_does_not_recommit_or_retrust(client) -> None:
    user = make_user("9800000700", role="shopper", trust_score=10)
    job_id, body, _rice, shop = _needs_review_job(client, user=user)
    url = f"/api/v1/ingest/jobs/{job_id}/confirm"

    first = client.post(url, body, format="json", headers={KEY_HEADER: "confirm-key-1"})
    assert first.status_code == 200
    first_envelope = envelope(first)
    assert first_envelope["data"]["status"] == "completed"
    assert REPLAY_HEADER not in first
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1
    user.refresh_from_db()
    assert user.trust_score == 11
    record = _record_for("ingest.confirm", "confirm-key-1")
    assert record.response_status == 200
    assert record.response_body == first_envelope
    committed_at = IngestionJob.objects.get(pk=job_id).committed_at

    replay = client.post(
        url, body, format="json", headers={KEY_HEADER: "confirm-key-1"}
    )
    assert replay.status_code == 200
    assert replay[REPLAY_HEADER] == "true"
    assert envelope(replay) == first_envelope
    assert replay.content == first.content
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1
    user.refresh_from_db()
    assert user.trust_score == 11
    assert IngestionJob.objects.get(pk=job_id).committed_at == committed_at

    # A different body (here: a different resolution) conflicts, no writes.
    other_product = make_product("Other Confirm Rice", name_ne=None, aliases=[])
    conflict = client.post(
        url,
        {
            "resolutions": [
                {"item_index": 0, "canonical_product_id": str(other_product.id)}
            ]
        },
        format="json",
        headers={KEY_HEADER: "confirm-key-1"},
    )
    assert conflict.status_code == 409
    assert error_data(conflict)["code"] == "idempotency_conflict"
    assert ShopPrice.objects.get().shop_id == shop.id
    assert PriceHistory.objects.count() == 1
    user.refresh_from_db()
    assert user.trust_score == 11


def test_same_key_on_a_different_confirm_job_conflicts(client) -> None:
    job_a, body_a, _rice, _shop = _needs_review_job(client)
    job_b, _body_b, _rice_b, _shop_b = _needs_review_job(client)

    first = client.post(
        f"/api/v1/ingest/jobs/{job_a}/confirm",
        body_a,
        format="json",
        headers={KEY_HEADER: "confirm-one-key"},
    )
    assert first.status_code == 200
    assert PriceHistory.objects.count() == 1

    # Same key + same JSON body but a different job id is a different request
    # (the path is part of the fingerprint) and must not replay job A's result.
    second = client.post(
        f"/api/v1/ingest/jobs/{job_b}/confirm",
        body_a,
        format="json",
        headers={KEY_HEADER: "confirm-one-key"},
    )
    assert second.status_code == 409
    assert error_data(second)["code"] == "idempotency_conflict"
    assert IngestionJob.objects.get(pk=job_b).status == "needs_review"
    assert PriceHistory.objects.count() == 1
    assert ShopPrice.objects.count() == 1


# --- validation -------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_key",
    ["", "has space", "bad/slash", "emoji-😀", "x" * 256],
)
def test_invalid_idempotency_key_is_rejected_without_writes(client, bad_key) -> None:
    shop = make_shop("Bad Key Shop")
    product = make_product("Bad Key Rice", name_ne=None, aliases=[])
    response = _post_prices(client, _price_body(shop, product), key=bad_key)
    assert response.status_code == 422
    error = error_data(response)
    assert error["code"] == "validation_failed"
    assert any(detail["field"] == "Idempotency-Key" for detail in error["details"])
    assert IdempotencyRecord.objects.count() == 0
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0


def test_allowed_key_characters_are_accepted(client) -> None:
    shop = make_shop("Charset Shop")
    product = make_product("Charset Rice", name_ne=None, aliases=[])
    key = "Az09._:-valid-key"
    response = _post_prices(client, _price_body(shop, product), key=key)
    assert response.status_code == 200
    assert _record_for("prices.manual", key).status == "completed"


def test_validation_error_rolls_back_the_key_so_corrected_retry_succeeds(client) -> None:
    shop = make_shop("Retry Shop")
    product = make_product("Retry Rice", name_ne=None, aliases=[])
    bad = _post_prices(
        client, _price_body(shop, product, -5.0), key="retry-key"
    )
    assert bad.status_code == 422
    assert IdempotencyRecord.objects.count() == 0
    assert PriceHistory.objects.count() == 0

    good = _post_prices(client, _price_body(shop, product, 88.0), key="retry-key")
    assert good.status_code == 200
    assert _record_for("prices.manual", "retry-key").status == "completed"
    assert PriceHistory.objects.count() == 1


def test_confirm_unknown_job_with_key_creates_no_record(client) -> None:
    response = client.post(
        f"/api/v1/ingest/jobs/{new_uuid()}/confirm",
        {"resolutions": []},
        format="json",
        headers={KEY_HEADER: "missing-job-key"},
    )
    assert response.status_code == 404
    assert IdempotencyRecord.objects.count() == 0


def test_reused_key_with_different_price_owner_or_shop_conflicts(client) -> None:
    shop_a = make_shop("A Shop")
    shop_b = make_shop("B Shop", 27.672, 85.322)
    product = make_product("Diff Body Rice", name_ne=None, aliases=[])
    body = _price_body(shop_a, product, 50.0)
    assert _post_prices(client, body, key="diff-key").status_code == 200
    # Same key, same price, different shop -> fingerprint differs -> conflict.
    response = _post_prices(
        client, _price_body(shop_b, product, 50.0), key="diff-key"
    )
    assert response.status_code == 409
    assert error_data(response)["code"] == "idempotency_conflict"
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1


def test_non_post_with_idempotency_key_and_bad_body_returns_405(client) -> None:
    response = client.put(
        PRICES_URL,
        {"not": "a price list"},
        format="json",
        headers={KEY_HEADER: "put-key"},
    )
    assert response.status_code == 405
    assert error_data(response)["code"] == "method_not_allowed"
    assert IdempotencyRecord.objects.count() == 0
    assert ShopPrice.objects.count() == 0


def test_complete_updating_zero_rows_rolls_back_business_writes(
    client, monkeypatch
) -> None:
    shop = make_shop("Complete Guard Shop")
    product = make_product("Complete Guard Rice", name_ne=None, aliases=[])

    def not_completed(self, record_id, **kwargs):
        return 0

    monkeypatch.setattr(
        "idempotency.managers.IdempotencyRecordQuerySet.complete",
        not_completed,
    )
    with pytest.raises(RuntimeError, match="was not completed"):
        _post_prices(client, _price_body(shop, product), key="complete-guard-key")

    # The incomplete idempotency transition rolled back claim and price writes.
    assert IdempotencyRecord.objects.count() == 0
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0


class _GeoSpy:
    def __init__(self) -> None:
        self.added: list[tuple] = []

    def add_shop(self, *args) -> None:
        self.added.append(args)


def test_idempotent_shop_create_dispatches_geo_sync_once_after_commit(
    client, settings, monkeypatch
) -> None:
    settings.GEO_BACKEND = "redis"
    geo = _GeoSpy()
    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: geo)
    body = _shop_body(name="Deferred Geo Shop")

    first = _post_shop(client, body, key="deferred-geo-key")
    assert first.status_code == 201
    assert len(geo.added) == 1
    assert geo.added[0][1] == "Deferred Geo Shop"
    assert Shop.objects.count() == 1
    assert OutboxEvent.objects.count() == 1
    assert OutboxEvent.objects.get().published_at is not None

    replay = _post_shop(client, body, key="deferred-geo-key")
    assert replay.status_code == 201
    assert replay[REPLAY_HEADER] == "true"
    assert len(geo.added) == 1  # replay does not dispatch again
    assert Shop.objects.count() == 1
    assert OutboxEvent.objects.count() == 1


def test_failed_idempotency_complete_does_not_dispatch_geo_before_rollback(
    client, settings, monkeypatch
) -> None:
    settings.GEO_BACKEND = "redis"
    geo = _GeoSpy()
    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: geo)

    def not_completed(self, record_id, **kwargs):
        return 0

    monkeypatch.setattr(
        "idempotency.managers.IdempotencyRecordQuerySet.complete",
        not_completed,
    )
    with pytest.raises(RuntimeError, match="was not completed"):
        _post_shop(client, _shop_body(name="Rolled Back Geo Shop"), key="rollback-geo-key")

    # The handler queued eager dispatch, but the outer atomic rolled back, so
    # no side effect (not even optional Redis GEO) may have run.
    assert geo.added == []
    assert Shop.objects.count() == 0
    assert OutboxEvent.objects.count() == 0
    assert IdempotencyRecord.objects.count() == 0


# --- auth/permission failures never create records --------------------------
def test_admin_403_does_not_create_a_record(client, settings) -> None:
    settings.ADMIN_TOKEN = "secret-admin-token"
    shop = make_shop("Auth Shop")
    product = make_product("Auth Rice", name_ne=None, aliases=[])
    body = _price_body(shop, product)

    missing = _post_prices(client, body, key="auth-key")
    assert missing.status_code == 403
    assert error_data(missing)["code"] == "forbidden"
    wrong = _post_prices(
        client, body, key="auth-key", headers={"X-Admin-Token": "nope"}
    )
    assert wrong.status_code == 403
    assert error_data(wrong)["code"] == "forbidden"
    assert IdempotencyRecord.objects.count() == 0
    assert PriceHistory.objects.count() == 0

    ok = _post_prices(
        client, body, key="auth-key", headers={"X-Admin-Token": "secret-admin-token"}
    )
    assert ok.status_code == 200
    assert PriceHistory.objects.count() == 1

    # Replays still pass the admin gate first: a tokenless retry gets 403.
    denied_replay = _post_prices(client, body, key="auth-key")
    assert denied_replay.status_code == 403
    assert error_data(denied_replay)["code"] == "forbidden"
    record = _record_for("prices.manual", "auth-key")
    assert record.status == "completed"


def test_admin_503_does_not_create_a_record(client, settings) -> None:
    settings.ADMIN_TOKEN = ""
    settings.ALLOW_INSECURE_DEV = False
    shop = make_shop("Unavailable Shop")
    product = make_product("Unavailable Rice", name_ne=None, aliases=[])
    response = _post_prices(client, _price_body(shop, product), key="unavailable-key")
    assert response.status_code == 503
    assert error_data(response)["code"] == "service_unavailable"
    assert IdempotencyRecord.objects.count() == 0
    assert PriceHistory.objects.count() == 0


# --- in-progress leases -----------------------------------------------------
def test_fresh_in_progress_record_returns_409_and_no_second_execution(client) -> None:
    shop = make_shop("Busy Shop")
    product = make_product("Busy Rice", name_ne=None, aliases=[])
    body = _price_body(shop, product)
    request_hash = request_fingerprint(
        method="POST",
        scope="prices.manual",
        path=PRICES_URL,
        payload=_validated_price_payload(body),
    )
    record = IdempotencyRecord.objects.create(
        scope="prices.manual",
        key="busy-key",
        request_hash=request_hash,
        status="in_progress",
        expires_at=timezone.now() + timedelta(hours=1),
    )
    fresh_updated_at = record.updated_at

    response = _post_prices(client, body, key="busy-key")

    assert response.status_code == 409
    error = error_data(response)
    assert error["code"] == "idempotency_in_progress"
    assert error["message"] == (
        "A request with this Idempotency-Key is still in progress"
    )
    assert error["details"] == []
    assert PriceHistory.objects.count() == 0
    assert ShopPrice.objects.count() == 0
    record.refresh_from_db()
    assert record.status == "in_progress"
    assert record.response_status is None
    assert record.response_body is None
    assert record.updated_at == fresh_updated_at


def test_stale_in_progress_record_is_taken_over_by_same_request(client) -> None:
    shop = make_shop("Stale Shop")
    product = make_product("Stale Rice", name_ne=None, aliases=[])
    body = _price_body(shop, product)
    request_hash = request_fingerprint(
        method="POST",
        scope="prices.manual",
        path=PRICES_URL,
        payload=_validated_price_payload(body),
    )
    record = IdempotencyRecord.objects.create(
        scope="prices.manual",
        key="stale-key",
        request_hash=request_hash,
        status="in_progress",
        expires_at=timezone.now() + timedelta(hours=1),
    )
    stale_time = timezone.now() - timedelta(seconds=120)  # lock timeout is 60s
    IdempotencyRecord.objects.filter(pk=record.pk).update(updated_at=stale_time)
    original_expiry = record.expires_at

    response = _post_prices(client, body, key="stale-key")

    assert response.status_code == 200
    assert REPLAY_HEADER not in response
    assert PriceHistory.objects.count() == 1
    record.refresh_from_db()
    assert record.pk == IdempotencyRecord.objects.get(scope="prices.manual", key="stale-key").pk
    assert record.status == "completed"
    assert record.response_status == 200
    assert record.updated_at > stale_time
    assert record.expires_at >= original_expiry

    replay = _post_prices(client, body, key="stale-key")
    assert replay[REPLAY_HEADER] == "true"
    assert PriceHistory.objects.count() == 1


def test_stale_in_progress_with_different_body_is_a_conflict(client) -> None:
    shop = make_shop("Stale Conflict Shop")
    product = make_product("Stale Conflict Rice", name_ne=None, aliases=[])
    record = IdempotencyRecord.objects.create(
        scope="prices.manual",
        key="stale-conflict-key",
        request_hash="0" * 64,
        status="in_progress",
        expires_at=timezone.now() + timedelta(hours=1),
    )
    IdempotencyRecord.objects.filter(pk=record.pk).update(
        updated_at=timezone.now() - timedelta(seconds=120)
    )
    response = _post_prices(
        client, _price_body(shop, product), key="stale-conflict-key"
    )
    assert response.status_code == 409
    assert error_data(response)["code"] == "idempotency_conflict"
    assert PriceHistory.objects.count() == 0
    record.refresh_from_db()
    assert record.status == "in_progress"
    assert record.request_hash == "0" * 64


# --- rollback on unexpected handler failure ---------------------------------
def test_handler_exception_rolls_back_idempotency_row_and_retry_succeeds(
    client, monkeypatch
) -> None:
    shop = make_shop("Crash Shop")
    product = make_product("Crash Rice", name_ne=None, aliases=[])
    body = _price_body(shop, product)
    from catalog.managers import ShopPriceQuerySet

    real_upsert = ShopPriceQuerySet.bulk_upsert_with_history
    calls = {"n": 0}

    def flaky(self, entries):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("price write crashed")
        return real_upsert(self, entries)

    monkeypatch.setattr(ShopPriceQuerySet, "bulk_upsert_with_history", flaky)

    with pytest.raises(RuntimeError, match="price write crashed"):
        _post_prices(client, body, key="crash-key")

    # The claim and any partial business writes rolled back together.
    assert IdempotencyRecord.objects.count() == 0
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0

    retry = _post_prices(client, body, key="crash-key")
    assert retry.status_code == 200
    assert REPLAY_HEADER not in retry
    assert calls["n"] == 2
    assert IdempotencyRecord.objects.get(scope="prices.manual", key="crash-key").status == "completed"
    assert ShopPrice.objects.count() == 1
    assert PriceHistory.objects.count() == 1


# --- manager semantics ------------------------------------------------------
def test_claim_complete_replay_conflict_expiry_and_takeover(settings) -> None:
    now = timezone.now()
    ttl = timedelta(hours=24)
    lock_timeout = timedelta(seconds=60)
    manager = IdempotencyRecord.objects

    claim = manager.claim(
        scope="test.scope",
        key="k1",
        request_hash="a" * 64,
        ttl=ttl,
        lock_timeout=lock_timeout,
        now=now,
    )
    record = claim.record
    assert claim.outcome is IdempotencyClaimOutcome.CLAIMED
    assert record.status == IdempotencyStatus.IN_PROGRESS.value
    assert record.response_status is None
    assert record.expires_at >= now + ttl - timedelta(seconds=1)

    # Duplicate insert path (IntegrityError) with same hash while fresh.
    duplicate = manager.claim(
        scope="test.scope",
        key="k1",
        request_hash="a" * 64,
        ttl=ttl,
        lock_timeout=lock_timeout,
        now=now + timedelta(seconds=10),
    )
    assert duplicate.outcome is IdempotencyClaimOutcome.IN_PROGRESS
    assert duplicate.record.pk == record.pk

    conflict = manager.claim(
        scope="test.scope",
        key="k1",
        request_hash="b" * 64,
        ttl=ttl,
        lock_timeout=lock_timeout,
        now=now + timedelta(seconds=10),
    )
    assert conflict.outcome is IdempotencyClaimOutcome.CONFLICT

    # Complete once; a second complete is a no-op.
    assert manager.complete(
        record.pk,
        response_status=200,
        response_body={"ok": True},
        now=now + timedelta(seconds=20),
    ) == 1
    assert manager.complete(
        record.pk, response_status=500, response_body={}, now=now + timedelta(seconds=21)
    ) == 0
    replay = manager.claim(
        scope="test.scope",
        key="k1",
        request_hash="a" * 64,
        ttl=ttl,
        lock_timeout=lock_timeout,
        now=now + timedelta(seconds=30),
    )
    assert replay.outcome is IdempotencyClaimOutcome.REPLAY
    assert replay.record.response_status == 200
    assert replay.record.response_body == {"ok": True}

    # Expired rows are treated as absent: a different request replaces it.
    later = now + ttl + timedelta(seconds=1)
    replaced_claim = manager.claim(
        scope="test.scope",
        key="k1",
        request_hash="c" * 64,
        ttl=ttl,
        lock_timeout=lock_timeout,
        now=later,
    )
    replaced = replaced_claim.record
    assert replaced_claim.outcome is IdempotencyClaimOutcome.CLAIMED
    assert replaced.pk == record.pk
    assert replaced.status == IdempotencyStatus.IN_PROGRESS.value
    assert replaced.request_hash == "c" * 64
    assert replaced.response_status is None
    assert replaced.response_body is None
    assert replaced.expires_at >= later + ttl - timedelta(seconds=1)

    # Stale in-progress lease (same fingerprint) can be taken over after the timeout.
    stale_now = later + lock_timeout + timedelta(seconds=1)
    taken = manager.claim(
        scope="test.scope",
        key="k1",
        request_hash="c" * 64,
        ttl=ttl,
        lock_timeout=lock_timeout,
        now=stale_now,
    )
    assert taken.outcome is IdempotencyClaimOutcome.CLAIMED
    assert taken.record.pk == record.pk

    # Scope isolates the same key on another operation.
    other = manager.claim(
        scope="test.other",
        key="k1",
        request_hash="c" * 64,
        ttl=ttl,
        lock_timeout=lock_timeout,
        now=now,
    )
    assert other.outcome is IdempotencyClaimOutcome.CLAIMED
    assert other.record.pk != record.pk


# --- retention task ---------------------------------------------------------
def test_purge_idempotency_task_deletes_only_expired_records() -> None:
    now = timezone.now()
    expired = IdempotencyRecord.objects.create(
        scope="prices.manual",
        key="expired",
        request_hash="a" * 64,
        status="completed",
        response_status=200,
        response_body={},
        expires_at=now - timedelta(seconds=1),
    )
    live = IdempotencyRecord.objects.create(
        scope="prices.manual",
        key="live",
        request_hash="a" * 64,
        status="completed",
        response_status=200,
        response_body={},
        expires_at=now + timedelta(hours=1),
    )
    stale_in_progress = IdempotencyRecord.objects.create(
        scope="shops.create",
        key="stale",
        request_hash="a" * 64,
        status="in_progress",
        expires_at=now - timedelta(hours=2),
    )

    assert purge_idempotency_task() == 2
    remaining = set(IdempotencyRecord.objects.values_list("pk", flat=True))
    assert remaining == {live.pk}
    assert expired.pk not in remaining
    assert stale_in_progress.pk not in remaining
    assert purge_idempotency_task() == 0


def test_replayed_response_after_price_history_was_already_written(client) -> None:
    """Replay must not append history or bump a second time even for existing rows."""
    shop = make_shop("Existing History Shop")
    product = make_product("Existing History Rice", name_ne=None, aliases=[])
    make_price(shop, product, 100.0)
    body = _price_body(shop, product, 130.0)
    first = _post_prices(client, body, key="history-key")
    assert first.status_code == 200
    assert PriceHistory.objects.count() == 1
    replay = _post_prices(client, body, key="history-key")
    assert replay[REPLAY_HEADER] == "true"
    assert PriceHistory.objects.count() == 1
    assert ShopPrice.objects.get().price_npr == 130
