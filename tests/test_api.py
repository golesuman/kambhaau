"""API contract tests: DRF APIClient against real rows in the SQLite test DB."""

from __future__ import annotations

import json

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection
from django.test.utils import CaptureQueriesContext

from catalog.ids import new_uuid
from catalog.models import IngestionJob, PriceHistory, Shop, ShopPrice
from services.optimizer import haversine_route_km, money
from tests.conftest import (
    envelope,
    error_data,
    make_price,
    make_product,
    make_shop,
    make_user,
    success_data,
)

pytestmark = pytest.mark.django_db


def _expect_error_envelope(payload: dict) -> dict:
    """Assert the wrapped error envelope (success/data/error/meta) and return error."""
    assert set(payload) == {"success", "data", "error", "meta"}
    assert payload["success"] is False
    assert payload["data"] is None
    assert payload["meta"] == {}
    error = payload["error"]
    assert set(error) == {"code", "message", "details"}
    assert isinstance(error["code"], str) and error["code"]
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["details"], list)
    return error


def test_health(client) -> None:
    for path in ("/health", "/api/v1/health"):
        response = client.get(path)
        assert response.status_code == 200
        # Health probes are the explicit non-envelope exception.
        assert response.json() == {"status": "ok"}


def test_search_shape_and_aliases(client) -> None:
    rice = make_product(
        aliases=("jeera masino", "chaamal", "chamal", "चामल"),
        name_ne="जीरा मसिनो चामल",
    )
    make_product(
        "Mustard Oil", name_ne="तोरीको तेल", aliases=["tori ko tel"], category="oils"
    )
    for query in ("chaamal", "chamal", "चामल", "jeera masino"):
        response = client.get("/api/v1/search", {"q": query, "limit": 5})
        assert response.status_code == 200, query
        payload = success_data(response)
        assert payload["query"] == query
        assert payload["results"][0]["id"] == str(rice.id)
        first = payload["results"][0]
        assert set(first) == {
            "id",
            "name_en",
            "name_ne",
            "brand",
            "category",
            "unit_value",
            "unit_type",
            "score",
            "min_nearby_price_npr",
        }
        assert first["min_nearby_price_npr"] is None
        assert first["score"] >= 0.25


def test_search_score_floor_and_ordering(client) -> None:
    exact = make_product("Chamal", name_ne=None, aliases=[])
    partial = make_product("Chamal Rice", name_ne=None, aliases=[])
    response = client.get("/api/v1/search", {"q": "chamal"})
    assert response.status_code == 200
    results = success_data(response)["results"]
    assert [item["id"] for item in results] == [str(exact.id), str(partial.id)]
    assert results[0]["score"] == 1.0
    assert results[0]["score"] > results[1]["score"]

    miss = client.get("/api/v1/search", {"q": "zzzzzzzz"})
    assert miss.status_code == 200
    assert success_data(miss)["results"] == []


def test_search_limit_cap_and_validation(client) -> None:
    rice = make_product("Rice", name_ne=None, aliases=["rice"])
    assert rice.id
    for params in (
        {"q": "rice", "limit": 0},
        {"q": "rice", "limit": 21},
        {"q": "rice", "limit": "many"},
        {"q": "rice", "radius_km": 0},
        {"q": "rice", "radius_km": 11},
        {"q": "", "limit": 5},
        {"q": "x" * 121},
        {"lat": 27.67, "lng": 85.32},
        {"q": "rice", "lat": 91, "lng": 85.32},
        {"q": "rice", "lat": 27.67, "lng": 181},
        {"q": "rice", "lat": "north", "lng": 85.32},
    ):
        response = client.get("/api/v1/search", params)
        assert response.status_code == 422, params
        assert _expect_error_envelope(response.json())["code"] == "validation_failed"


def test_search_typo_finds_product_without_exact_alias(client) -> None:
    rice = make_product("Jeera Masino Rice", name_ne=None, aliases=["chaamal"])
    response = client.get("/api/v1/search", {"q": "chamal"})
    assert response.status_code == 200
    assert str(rice.id) in [r["id"] for r in success_data(response)["results"]]


def test_search_honours_limit(client) -> None:
    make_product("Chamal", name_ne=None, aliases=[])
    make_product("Chamal Rice", name_ne=None, aliases=[])
    response = client.get("/api/v1/search", {"q": "chamal", "limit": 1})
    assert response.status_code == 200
    results = success_data(response)["results"]
    assert len(results) == 1
    assert results[0]["name_en"] == "Chamal"


def test_search_requires_both_coordinates_and_min_price_is_null_without_them(
    client,
) -> None:
    rice = make_product("Rice", name_ne=None, aliases=["rice"])
    shop_row = make_shop()
    make_price(shop_row, rice, 100.0)

    half_coords = client.get("/api/v1/search", {"q": "rice", "lat": 27.67})
    assert half_coords.status_code == 422
    error = _expect_error_envelope(half_coords.json())
    assert error["code"] == "validation_failed"
    assert any(
        "supplied together" in detail["reason"] for detail in error["details"]
    )

    response = client.get("/api/v1/search", {"q": "rice"})
    assert response.status_code == 200
    assert success_data(response)["results"][0]["min_nearby_price_npr"] is None


def test_search_min_nearby_price_uses_only_nearby_in_stock_prices(client) -> None:
    rice = make_product("Jeera Masino Rice", aliases=["chaamal"])
    near = make_shop("Near", 27.671, 85.321)
    near_other = make_shop("Near Other", 27.673, 85.322)
    far = make_shop("Far", 27.75, 85.40)  # ~9 km away, outside the 3 km radius
    make_price(near, rice, 120.0)
    make_price(near_other, rice, 90.0, in_stock=False)
    make_price(far, rice, 10.0)

    response = client.get(
        "/api/v1/search",
        {"q": "chaamal", "lat": 27.67, "lng": 85.32, "radius_km": 3.0},
    )
    assert response.status_code == 200
    result = success_data(response)["results"][0]
    assert result["id"] == str(rice.id)
    assert result["min_nearby_price_npr"] == 120.0


def test_repeated_search_uses_short_lived_cache(client, settings) -> None:
    settings.SEARCH_CACHE_TTL_SECONDS = 15.0
    rice = make_product("Cached Rice", name_ne=None, aliases=["chaamal"])
    params = {"q": "chaamal", "limit": 5}
    first = client.get("/api/v1/search", params)
    assert first.status_code == 200
    assert success_data(first)["results"][0]["id"] == str(rice.id)

    with CaptureQueriesContext(connection) as queries:
        second = client.get("/api/v1/search", params)
    assert second.status_code == 200
    assert success_data(second) == success_data(first)
    assert len(queries) == 0  # served from the in-process cache

    # A different query is a different cache key and hits the database again.
    with CaptureQueriesContext(connection) as other_queries:
        assert client.get("/api/v1/search", {"q": "cached", "limit": 5}).status_code == 200
    assert len(other_queries) > 0


def test_shops_nearby_radius_and_sorting(client) -> None:
    near = make_shop("Near Store", 27.671, 85.321, ward_or_area="Jawalakhel")
    middle = make_shop("Middle Store", 27.68, 85.33, ward_or_area="Pulchowk")
    far = make_shop("Far Store", 27.75, 85.40, ward_or_area="Satdobato")
    make_shop("Inactive", 27.671, 85.321, is_active=False)

    response = client.get(
        "/api/v1/shops/nearby", {"lat": 27.67, "lng": 85.32, "radius_km": 3.0}
    )
    assert response.status_code == 200
    shops = success_data(response)["shops"]
    assert [item["id"] for item in shops] == [str(near.id), str(middle.id)]
    assert shops[0]["ward_or_area"] == "Jawalakhel"
    assert shops[0]["distance_km"] <= shops[1]["distance_km"]
    assert set(shops[0]) == {
        "id",
        "name",
        "ward_or_area",
        "lat",
        "lng",
        "distance_km",
        "is_verified_merchant",
    }
    assert str(far.id) not in {item["id"] for item in shops}

    tighter = client.get(
        "/api/v1/shops/nearby", {"lat": 27.67, "lng": 85.32, "radius_km": 0.5}
    )
    assert [item["id"] for item in success_data(tighter)["shops"]] == [str(near.id)]

    for params in (
        {"lng": 85.32},
        {"lat": 27.67},
        {"lat": 91, "lng": 85.32},
        {"lat": 27.67, "lng": 181},
        {"lat": 27.67, "lng": 85.32, "radius_km": 0},
        {"lat": 27.67, "lng": 85.32, "radius_km": 11},
    ):
        bad = client.get("/api/v1/shops/nearby", params)
        assert bad.status_code == 422, params
        assert _expect_error_envelope(bad.json())["code"] == "validation_failed"


def test_basket_optimize_api_ranking_by_landed_cost(client) -> None:
    rice = make_product("Rice", name_ne=None, aliases=[])
    oil = make_product("Oil", name_ne=None, aliases=[])
    nearby_shop = make_shop("Nearby", 27.671, 85.321)  # ~0.16 km
    cheap_shop = make_shop("Cheap", 27.676, 85.326)  # ~0.8 km but cheaper goods
    make_price(nearby_shop, rice, 100.0)
    make_price(nearby_shop, oil, 200.0)
    make_price(cheap_shop, rice, 90.0)
    make_price(cheap_shop, oil, 190.0)

    response = client.post(
        "/api/v1/basket/optimize",
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "radius_km": 3.0,
            "travel_mode": "motorbike",
            "allow_split_stops": True,
            "items": [
                {"product_id": str(rice.id), "qty": 2},
                {"product_id": str(oil.id), "qty": 1},
            ],
        },
        format="json",
    )
    assert response.status_code == 200
    payload = success_data(response)
    assert payload["count"] == 2
    assert payload["routing"] == "haversine_fallback"
    totals = [option["total_landed_cost_npr"] for option in payload["results"]]
    assert totals == sorted(totals)
    assert payload["results"][0]["shop"]["id"] == str(cheap_shop.id)
    for option in payload["results"]:
        assert option["item_subtotal"] in {370.0, 400.0}
        shop_card = option["shop"]
        route_km = haversine_route_km(
            [(27.67, 85.32), (shop_card["lat"], shop_card["lng"]), (27.67, 85.32)]
        )
        assert option["round_trip_km"] == money(route_km)
        assert option["travel_cost"] == money(route_km * 4.5)
        assert option["total_landed_cost_npr"] == money(
            option["item_subtotal"] + option["travel_cost"]
        )
        assert [line["qty"] for line in option["lines"]] == [2.0, 1.0]
        assert all(line["is_stale"] is False for line in option["lines"])
        assert set(option["lines"][0]) == {
            "product_id",
            "name_en",
            "name_ne",
            "qty",
            "unit_price",
            "line_total",
            "is_stale",
        }


def test_basket_optimize_split_stops_via_api(client) -> None:
    rice = make_product("Rice", name_ne=None, aliases=[])
    oil = make_product("Oil", name_ne=None, aliases=[])
    shop_a = make_shop("Shop A", 27.671, 85.321)
    shop_b = make_shop("Shop B", 27.672, 85.322)
    make_price(shop_a, rice, 100.0)
    make_price(shop_a, oil, 400.0)
    make_price(shop_b, rice, 400.0)
    make_price(shop_b, oil, 100.0)
    body = {
        "user_lat": 27.67,
        "user_lng": 85.32,
        "radius_km": 3.0,
        "travel_mode": "motorbike",
        "allow_split_stops": True,
        "items": [
            {"product_id": str(rice.id), "qty": 1},
            {"product_id": str(oil.id), "qty": 1},
        ],
    }
    response = client.post("/api/v1/basket/optimize", body, format="json")
    assert response.status_code == 200
    payload = success_data(response)
    split = payload["best_split"]
    assert split is not None
    assert len(split["stops"]) == 2
    assert {stop["shop"]["id"] for stop in split["stops"]} == {
        str(shop_a.id),
        str(shop_b.id),
    }
    assert split["item_subtotal"] == 200.0
    assert split["savings_npr"] > 0
    assert split["total_landed_cost_npr"] < payload["results"][0]["total_landed_cost_npr"]
    assert split["total_landed_cost_npr"] == money(
        split["item_subtotal"] + split["travel_cost"]
    )
    for stop in split["stops"]:
        assert stop["item_subtotal"] == money(
            sum(line["line_total"] for line in stop["lines"])
        )

    no_split = client.post(
        "/api/v1/basket/optimize",
        {**body, "allow_split_stops": False},
        format="json",
    )
    assert no_split.status_code == 200
    assert success_data(no_split)["best_split"] is None


def test_basket_optimize_validation_envelope(client) -> None:
    response = client.post("/api/v1/basket/optimize", {"items": []}, format="json")
    assert response.status_code == 422
    error = _expect_error_envelope(response.json())
    assert error["code"] == "validation_failed"
    assert {detail["field"] for detail in error["details"]} >= {
        "user_lat",
        "user_lng",
        "travel_mode",
        "items",
    }
    assert all(set(detail) == {"field", "reason"} for detail in error["details"])

    rice = make_product("Rice", name_ne=None, aliases=[])
    for body in (
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "travel_mode": "rocket",
            "items": [{"product_id": str(rice.id), "qty": 1}],
        },
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "travel_mode": "motorbike",
            "items": [{"product_id": str(rice.id), "qty": 0}],
        },
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "travel_mode": "motorbike",
            "radius_km": 0,
            "items": [{"product_id": str(rice.id), "qty": 1}],
        },
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "travel_mode": "motorbike",
            "radius_km": 11,
            "items": [{"product_id": str(rice.id), "qty": 1}],
        },
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "travel_mode": "motorbike",
            "items": [{"product_id": str(rice.id), "qty": 1}] * 101,
        },
        {
            "user_lat": 91,
            "user_lng": 85.32,
            "travel_mode": "motorbike",
            "items": [{"product_id": str(rice.id), "qty": 1}],
        },
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "travel_mode": "motorbike",
            "items": [],
        },
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "travel_mode": "motorbike",
            "items": [{"product_id": "not-a-uuid", "qty": 1}],
        },
    ):
        bad = client.post("/api/v1/basket/optimize", body, format="json")
        assert bad.status_code == 422, body
        assert _expect_error_envelope(bad.json())["code"] == "validation_failed"

    malformed = client.post(
        "/api/v1/basket/optimize", data="{not json", content_type="application/json"
    )
    assert malformed.status_code == 422
    assert _expect_error_envelope(malformed.json())["code"] == "validation_failed"


def test_manual_prices_upsert_and_validation(client) -> None:
    shop_row = make_shop()
    product_row = make_product("Rice", name_ne=None, aliases=[])
    shop_id = str(shop_row.id)
    product_id = str(product_row.id)
    response = client.post(
        "/api/v1/prices/manual",
        [
            {
                "shop_id": shop_id,
                "product_id": product_id,
                "price_npr": 125.5,
                "source_type": "merchant_manual",
            }
        ],
        format="json",
    )
    assert response.status_code == 200
    payload = success_data(response)
    assert payload["updated"] == 1
    assert len(payload["price_ids"]) == 1
    assert product_row.id

    row = ShopPrice.objects.get(shop_id=shop_row.id, product_id=product_row.id)
    assert str(row.id) == payload["price_ids"][0]
    assert float(row.price_npr) == 125.5
    assert row.source_type == "merchant_manual"
    assert row.submitted_by is None
    assert PriceHistory.objects.count() == 1

    # Upsert the same pair and add another pair; history appends for each write.
    other_product = make_product("Oil", name_ne=None, aliases=[])
    batch = client.post(
        "/api/v1/prices/manual",
        [
            {
                "shop_id": shop_id,
                "product_id": product_id,
                "price_npr": 130,
                "source_type": "crowd_manual",
                "submitted_by": None,
            },
            {
                "shop_id": shop_id,
                "product_id": str(other_product.id),
                "price_npr": 80.25,
                "source_type": "crowd_receipt",
            },
        ],
        format="json",
    )
    assert batch.status_code == 200
    assert success_data(batch)["updated"] == 2
    assert ShopPrice.objects.count() == 2
    assert PriceHistory.objects.count() == 3
    row.refresh_from_db()
    assert float(row.price_npr) == 130.0
    assert row.source_type == "crowd_manual"

    for body in (
        [
            {
                "shop_id": shop_id,
                "product_id": product_id,
                "price_npr": 0,
                "source_type": "merchant_manual",
            }
        ],
        [
            {
                "shop_id": shop_id,
                "product_id": product_id,
                "price_npr": 10,
                "source_type": "bogus_source",
            }
        ],
        [
            {
                "shop_id": "not-a-uuid",
                "product_id": product_id,
                "price_npr": 10,
                "source_type": "merchant_manual",
            }
        ],
        {"shop_id": shop_id},
    ):
        bad = client.post("/api/v1/prices/manual", body, format="json")
        assert bad.status_code == 422, body
        assert _expect_error_envelope(bad.json())["code"] == "validation_failed"
    # Failed validations never wrote anything.
    assert PriceHistory.objects.count() == 3


def test_manual_prices_unknown_references_return_field_422(client) -> None:
    shop_row = make_shop()
    product_row = make_product("Rice", name_ne=None, aliases=[])
    response = client.post(
        "/api/v1/prices/manual",
        [
            {
                "shop_id": str(new_uuid()),
                "product_id": str(product_row.id),
                "price_npr": 10,
                "source_type": "merchant_manual",
            },
            {
                "shop_id": str(shop_row.id),
                "product_id": str(new_uuid()),
                "price_npr": 10,
                "source_type": "merchant_manual",
            },
        ],
        format="json",
    )
    assert response.status_code == 422
    error = _expect_error_envelope(response.json())
    assert error["code"] == "validation_failed"
    details = {detail["field"]: detail["reason"] for detail in error["details"]}
    assert details["0.shop_id"] == "shop not found"
    assert details["1.product_id"] == "product not found"
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0


def test_malformed_json_maps_to_422_envelope(client) -> None:
    response = client.post(
        "/api/v1/basket/optimize", data="{not json", content_type="application/json"
    )
    assert response.status_code == 422
    error = _expect_error_envelope(response.json())
    assert error["code"] == "validation_failed"
    assert error["details"] == [{"field": "body", "reason": "malformed JSON"}]


def test_oversized_content_length_is_rejected_before_parsing(
    client, settings, monkeypatch
) -> None:
    settings.MAX_REQUEST_BODY_BYTES = 2048
    from django.core.files.uploadhandler import TemporaryFileUploadHandler
    from rest_framework.parsers import MultiPartParser

    def fail_parse(self, *args, **kwargs):
        raise AssertionError("multipart parsing must not run for oversized bodies")

    def fail_read(self, *args, **kwargs):
        raise AssertionError("upload handler must not run for oversized bodies")

    def fail_spool(self, *args, **kwargs):
        raise AssertionError("no upload may spool to a temp file for oversized bodies")

    monkeypatch.setattr(MultiPartParser, "parse", fail_parse)
    monkeypatch.setattr("api.views._read_upload", fail_read)
    monkeypatch.setattr(TemporaryFileUploadHandler, "new_file", fail_spool)

    # Multipart ingest request whose Content-Length exceeds the gate.
    oversized = SimpleUploadedFile(
        "note.json", b"x" * (settings.MAX_REQUEST_BODY_BYTES + 100), content_type="application/json"
    )
    response = client.post(
        "/api/v1/ingest/voice", {"file": oversized}, format="multipart"
    )
    assert response.status_code == 413
    error = error_data(response, status_code=413)
    assert error == {
        "code": "payload_too_large",
        "message": "upload too large",
        "details": [],
    }
    assert IngestionJob.objects.count() == 0

    # The same Content-Length gate applies to JSON endpoints.
    big_json = json.dumps({"padding": "x" * (settings.MAX_REQUEST_BODY_BYTES + 100)})
    json_response = client.post(
        "/api/v1/basket/optimize", data=big_json, content_type="application/json"
    )
    assert json_response.status_code == 413
    assert error_data(json_response)["code"] == "payload_too_large"


def test_file_upload_memory_threshold_matches_request_body_cap(settings) -> None:
    assert settings.FILE_UPLOAD_MAX_MEMORY_SIZE == settings.MAX_REQUEST_BODY_BYTES
    assert settings.DATA_UPLOAD_MAX_MEMORY_SIZE >= settings.MAX_REQUEST_BODY_BYTES
    assert settings.MAX_REQUEST_BODY_BYTES > settings.MAX_UPLOAD_BYTES


def test_oversized_request_body_maps_to_413_envelope(client, settings) -> None:
    settings.DATA_UPLOAD_MAX_MEMORY_SIZE = 100
    raw = json.dumps(
        {
            "user_lat": 27.67,
            "user_lng": 85.32,
            "travel_mode": "motorbike",
            "items": [{"product_id": str(new_uuid()), "qty": 1}],
        }
    )
    assert len(raw) > 100
    response = client.post(
        "/api/v1/basket/optimize", data=raw, content_type="application/json"
    )
    assert response.status_code == 413
    error = _expect_error_envelope(response.json())
    assert error["code"] == "payload_too_large"


def test_integrity_errors_map_to_generic_422_envelope() -> None:
    from api.exceptions import error_envelope_handler

    exc = IntegrityError(
        'duplicate key value violates unique constraint "secret_constraint"'
    )
    response = error_envelope_handler(exc, {})
    assert response is not None
    assert response.status_code == 422
    body = response.data
    assert body["success"] is False and body["data"] is None and body["meta"] == {}
    assert body["error"]["code"] == "validation_failed"
    assert body["error"]["details"] == []
    assert "secret_constraint" not in json.dumps(body)
    assert "duplicate key" not in json.dumps(body)


def test_shop_registration_and_validation(client) -> None:
    owner = make_user("9811111111", role="merchant")
    response = client.post(
        "/api/v1/shops",
        {
            "name": "New Kirana",
            "ward_or_area": "Lagankhel",
            "lat": 27.678,
            "lng": 85.324,
            "owner_id": str(owner.id),
        },
        format="json",
    )
    assert response.status_code == 201
    payload = success_data(response)
    assert payload["name"] == "New Kirana"
    assert payload["distance_km"] is None
    row = Shop.objects.get(id=payload["id"])
    assert row.owner_id == owner.id
    assert row.is_active is True
    assert Shop.objects.count() == 1

    for body in (
        {"name": "", "lat": 27.67, "lng": 85.32},
        {"name": "Bad Lat", "lat": 95, "lng": 85.32},
        {"name": "Bad Lng", "lat": 27.67, "lng": -181},
        {"name": "Bad Owner", "lat": 27.67, "lng": 85.32, "owner_id": "nope"},
    ):
        bad = client.post("/api/v1/shops", body, format="json")
        assert bad.status_code == 422, body
        assert _expect_error_envelope(bad.json())["code"] == "validation_failed"

    missing_owner = client.post(
        "/api/v1/shops",
        {
            "name": "Ghost Owner",
            "lat": 27.67,
            "lng": 85.32,
            "owner_id": str(new_uuid()),
        },
        format="json",
    )
    assert missing_owner.status_code == 422
    owner_error = _expect_error_envelope(missing_owner.json())
    assert owner_error["code"] == "validation_failed"
    assert owner_error["details"] == [
        {"field": "owner_id", "reason": "owner not found"}
    ]
    assert Shop.objects.count() == 1


def test_admin_gate_fails_closed_and_dev_bypass_rules(client, settings) -> None:
    shop_row = make_shop()
    product_row = make_product("Rice", name_ne=None, aliases=[])
    body = [
        {
            "shop_id": str(shop_row.id),
            "product_id": str(product_row.id),
            "price_npr": 125.5,
            "source_type": "merchant_manual",
        }
    ]
    settings.ADMIN_TOKEN = ""
    settings.ALLOW_INSECURE_DEV = False
    unset = client.post(
        "/api/v1/prices/manual",
        body,
        format="json",
        headers={"X-Admin-Token": "anything"},
    )
    assert unset.status_code == 503
    assert _expect_error_envelope(unset.json())["code"] == "service_unavailable"

    settings.ADMIN_TOKEN = "secret"
    wrong = client.post(
        "/api/v1/prices/manual", body, format="json", headers={"X-Admin-Token": "wrong"}
    )
    assert wrong.status_code == 403
    assert _expect_error_envelope(wrong.json())["code"] == "forbidden"
    missing = client.post("/api/v1/prices/manual", body, format="json")
    assert missing.status_code == 403

    allowed = client.post(
        "/api/v1/prices/manual",
        body,
        format="json",
        headers={"X-Admin-Token": "secret"},
    )
    assert allowed.status_code == 200

    # Dev bypass only when ADMIN_TOKEN is unset AND ALLOW_INSECURE_DEV is true.
    settings.ADMIN_TOKEN = ""
    settings.ALLOW_INSECURE_DEV = True
    assert client.post("/api/v1/prices/manual", body, format="json").status_code == 200
    settings.ADMIN_TOKEN = "secret"
    assert (
        client.post(
            "/api/v1/prices/manual", body, format="json", headers={"X-Admin-Token": "wrong"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/shops",
            {"name": "Gated", "lat": 27.67, "lng": 85.32},
            format="json",
            headers={"X-Admin-Token": "wrong"},
        ).status_code
        == 403
    )


def test_http_errors_use_error_envelope(client) -> None:
    missing = client.get("/api/v1/no-such-route")
    assert missing.status_code == 404
    assert envelope(missing) == {
        "success": False,
        "data": None,
        "error": {"code": "not_found", "message": "Not Found", "details": []},
        "meta": {},
    }

    bad_upload = client.post(
        "/api/v1/ingest/voice",
        {"file": SimpleUploadedFile("bad.txt", b"text", content_type="text/plain")},
        format="multipart",
    )
    assert bad_upload.status_code == 415
    assert _expect_error_envelope(bad_upload.json())["code"] == "unsupported_media_type"

    method = client.put("/api/v1/search")
    assert method.status_code == 405
    assert _expect_error_envelope(method.json())["code"] == "method_not_allowed"

    no_file = client.post("/api/v1/ingest/voice", {}, format="multipart")
    assert no_file.status_code == 422
    error = _expect_error_envelope(no_file.json())
    assert error["code"] == "validation_failed"
    assert error["details"][0]["field"] == "file"


def test_envelope_key_order_is_stable_for_success_and_errors(client) -> None:
    ok = client.get("/api/v1/search", {"q": "no-such-item"})
    assert ok.status_code == 200
    ok_pairs = json.loads(ok.content, object_pairs_hook=list)
    assert [key for key, _ in ok_pairs] == ["success", "data", "error", "meta"]

    bad = client.get("/api/v1/search", {"q": ""})
    assert bad.status_code == 422
    bad_pairs = json.loads(bad.content, object_pairs_hook=list)
    assert [key for key, _ in bad_pairs] == ["success", "data", "error", "meta"]
    fields = dict(bad_pairs)
    assert fields["success"] is False and fields["data"] is None
    assert [key for key, _ in fields["error"]] == ["code", "message", "details"]
    assert [key for key, _ in fields["meta"]] == []


def test_every_api_endpoint_uses_the_envelope(client) -> None:
    """Smoke-check each endpoint family returns success/data/error/meta."""
    product = make_product("Envelope Rice", name_ne=None, aliases=[])
    shop = make_shop("Envelope Shop")
    make_price(shop, product, 100.0)

    ok_responses = [
        client.get("/api/v1/search", {"q": "envelope"}),
        client.get("/api/v1/shops/nearby", {"lat": 27.67, "lng": 85.32}),
        client.post(
            "/api/v1/basket/optimize",
            {
                "user_lat": 27.67,
                "user_lng": 85.32,
                "travel_mode": "walking",
                "items": [{"product_id": str(product.id), "qty": 1}],
            },
            format="json",
        ),
        client.post(
            "/api/v1/shops",
            {"name": "Envelope New", "lat": 27.67, "lng": 85.32},
            format="json",
        ),
        client.post(
            "/api/v1/prices/manual",
            [
                {
                    "shop_id": str(shop.id),
                    "product_id": str(product.id),
                    "price_npr": 120.0,
                    "source_type": "merchant_manual",
                }
            ],
            format="json",
        ),
    ]
    for response in ok_responses:
        assert response.status_code in (200, 201), response.content
        success_data(response)  # asserts the full envelope

    # Health stays plain (the documented exception).
    assert client.get("/health").json() == {"status": "ok"}


def test_cors_exposes_idempotency_replayed_header(client, settings) -> None:
    assert settings.CORS_EXPOSE_HEADERS == ["Idempotency-Replayed"]
    response = client.get(
        "/api/v1/search",
        {"q": "no-such-item"},
        HTTP_ORIGIN="http://localhost:5173",
    )
    assert response.status_code == 200
    assert "idempotency-replayed" in response["access-control-expose-headers"].lower()


def test_cors_preflight_allows_only_contract_headers(client) -> None:
    response = client.options(
        "/api/v1/search",
        HTTP_ORIGIN="http://localhost:5173",
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="x-admin-token",
    )
    assert response.status_code == 200
    assert response["access-control-allow-origin"] == "http://localhost:5173"
    allowed_headers = response["access-control-allow-headers"].lower()
    assert "content-type" in allowed_headers
    assert "x-admin-token" in allowed_headers
    assert "idempotency-key" in allowed_headers
    assert "access-control-allow-credentials" not in response
    assert set(response["access-control-allow-methods"].replace(" ", "").split(",")) == {
        "GET",
        "POST",
        "OPTIONS",
    }
