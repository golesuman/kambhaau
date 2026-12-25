"""Request validators and response serializers for the /api/v1 contract.

Request validation mirrors the original Pydantic models (ranges, enums, >0
quantities/prices, lat/lng ranges, item_index >= 0). Response serializers read
the dataclasses produced by services and the model instances returned by custom
QuerySets.
"""

from __future__ import annotations

import math
from typing import Any

from rest_framework import serializers

TRAVEL_MODES = ("walking", "motorbike", "public_transport", "car")
SOURCE_TYPES = (
    "merchant_manual",
    "merchant_voice",
    "merchant_ocr",
    "crowd_receipt",
    "crowd_manual",
)
IMAGE_INPUT_TYPES = ("receipt_photo", "shelf_photo", "shopping_list_photo")


def _require_finite(value: float, field: str) -> float:
    if not math.isfinite(value):
        raise serializers.ValidationError(f"{field} must be a finite number")
    return value


def _validate_lat(value: float) -> float:
    _require_finite(value, "lat")
    if not -90.0 <= value <= 90.0:
        raise serializers.ValidationError("lat must be between -90 and 90")
    return value


def _validate_lng(value: float) -> float:
    _require_finite(value, "lng")
    if not -180.0 <= value <= 180.0:
        raise serializers.ValidationError("lng must be between -180 and 180")
    return value


# --- Search -----------------------------------------------------------------
class SearchQuerySerializer(serializers.Serializer):
    q = serializers.CharField(min_length=1, max_length=120)
    lat = serializers.FloatField(required=False, allow_null=True)
    lng = serializers.FloatField(required=False, allow_null=True)
    radius_km = serializers.FloatField(required=False, allow_null=True, default=None)
    limit = serializers.IntegerField(required=False, default=20)

    def validate_lat(self, value: float | None) -> float | None:
        return None if value is None else _validate_lat(value)

    def validate_lng(self, value: float | None) -> float | None:
        return None if value is None else _validate_lng(value)

    def validate_radius_km(self, value: float | None) -> float | None:
        if value is None:
            return None
        _require_finite(value, "radius_km")
        if not 0 < value <= 10:
            raise serializers.ValidationError(
                "radius_km must be greater than 0 and at most 10"
            )
        return value

    def validate_limit(self, value: int) -> int:
        if not 1 <= value <= 20:
            raise serializers.ValidationError("limit must be between 1 and 20")
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if (attrs.get("lat") is None) != (attrs.get("lng") is None):
            raise serializers.ValidationError("lat and lng must be supplied together")
        return attrs


class SearchResultSerializer(serializers.Serializer):
    id = serializers.CharField()
    name_en = serializers.CharField()
    name_ne = serializers.CharField(allow_null=True)
    brand = serializers.CharField(allow_null=True)
    category = serializers.CharField()
    unit_value = serializers.FloatField()
    unit_type = serializers.CharField()
    score = serializers.FloatField()
    min_nearby_price_npr = serializers.FloatField(allow_null=True)


class SearchResponseSerializer(serializers.Serializer):
    query = serializers.CharField()
    results = SearchResultSerializer(many=True)


# --- Shops ------------------------------------------------------------------
class NearbyShopsQuerySerializer(serializers.Serializer):
    lat = serializers.FloatField()
    lng = serializers.FloatField()
    radius_km = serializers.FloatField(required=False, default=3.0)

    def validate_lat(self, value: float) -> float:
        return _validate_lat(value)

    def validate_lng(self, value: float) -> float:
        return _validate_lng(value)

    def validate_radius_km(self, value: float) -> float:
        _require_finite(value, "radius_km")
        if not 0 < value <= 10:
            raise serializers.ValidationError(
                "radius_km must be greater than 0 and at most 10"
            )
        return value


class ShopOutSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    ward_or_area = serializers.CharField(allow_null=True)
    lat = serializers.FloatField()
    lng = serializers.FloatField()
    distance_km = serializers.FloatField(allow_null=True)
    is_verified_merchant = serializers.BooleanField()


class ShopCreateSerializer(serializers.Serializer):
    name = serializers.CharField(min_length=1, max_length=150)
    ward_or_area = serializers.CharField(
        max_length=100, required=False, allow_null=True, allow_blank=True
    )
    lat = serializers.FloatField()
    lng = serializers.FloatField()
    owner_id = serializers.UUIDField(required=False, allow_null=True)

    def validate_lat(self, value: float) -> float:
        return _validate_lat(value)

    def validate_lng(self, value: float) -> float:
        return _validate_lng(value)


# --- Basket -----------------------------------------------------------------
class BasketItemRequestSerializer(serializers.Serializer):
    product_id = serializers.UUIDField()
    qty = serializers.FloatField()

    def validate_qty(self, value: float) -> float:
        _require_finite(value, "qty")
        if value <= 0:
            raise serializers.ValidationError("qty must be greater than zero")
        return value


class BasketOptimizeRequestSerializer(serializers.Serializer):
    user_lat = serializers.FloatField()
    user_lng = serializers.FloatField()
    radius_km = serializers.FloatField(required=False, default=3.0)
    travel_mode = serializers.ChoiceField(choices=TRAVEL_MODES)
    allow_split_stops = serializers.BooleanField(required=False, default=True)
    items = BasketItemRequestSerializer(many=True, max_length=100)

    def validate_user_lat(self, value: float) -> float:
        _require_finite(value, "user_lat")
        if not -90.0 <= value <= 90.0:
            raise serializers.ValidationError("user_lat must be between -90 and 90")
        return value

    def validate_user_lng(self, value: float) -> float:
        _require_finite(value, "user_lng")
        if not -180.0 <= value <= 180.0:
            raise serializers.ValidationError("user_lng must be between -180 and 180")
        return value

    def validate_radius_km(self, value: float) -> float:
        _require_finite(value, "radius_km")
        if not 0 < value <= 10:
            raise serializers.ValidationError(
                "radius_km must be greater than 0 and at most 10"
            )
        return value

    def validate_items(self, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not value:
            raise serializers.ValidationError("items must contain at least one item")
        return value


class ShopCardSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    ward_or_area = serializers.CharField(allow_null=True)
    lat = serializers.FloatField()
    lng = serializers.FloatField()
    is_verified_merchant = serializers.BooleanField()


class BasketLineSerializer(serializers.Serializer):
    product_id = serializers.CharField()
    name_en = serializers.CharField()
    name_ne = serializers.CharField(allow_null=True)
    qty = serializers.FloatField()
    unit_price = serializers.FloatField()
    line_total = serializers.FloatField()
    is_stale = serializers.BooleanField()


class BasketOptionSerializer(serializers.Serializer):
    shop = ShopCardSerializer()
    lines = BasketLineSerializer(many=True)
    item_subtotal = serializers.FloatField()
    round_trip_km = serializers.FloatField()
    travel_cost = serializers.FloatField()
    total_landed_cost_npr = serializers.FloatField()


class MissingItemSerializer(serializers.Serializer):
    product_id = serializers.CharField()
    name_en = serializers.CharField()
    name_ne = serializers.CharField(allow_null=True)


class PartialOptionSerializer(serializers.Serializer):
    shop = ShopCardSerializer()
    lines = BasketLineSerializer(many=True)
    missing_items = MissingItemSerializer(many=True)
    missing_count = serializers.IntegerField()
    item_subtotal = serializers.FloatField()
    total_landed_cost_npr = serializers.FloatField()


class SplitStopSerializer(serializers.Serializer):
    shop = ShopCardSerializer()
    lines = BasketLineSerializer(many=True)
    item_subtotal = serializers.FloatField()


class BestSplitSerializer(serializers.Serializer):
    stops = SplitStopSerializer(many=True)
    item_subtotal = serializers.FloatField()
    total_km = serializers.FloatField()
    travel_cost = serializers.FloatField()
    total_landed_cost_npr = serializers.FloatField()
    savings_npr = serializers.FloatField()


class BasketOptimizeResponseSerializer(serializers.Serializer):
    results = BasketOptionSerializer(many=True)
    partial_options = PartialOptionSerializer(many=True)
    best_split = BestSplitSerializer(allow_null=True)
    routing = serializers.CharField()
    count = serializers.IntegerField()


# --- Prices -----------------------------------------------------------------
class ManualPriceEntrySerializer(serializers.Serializer):
    shop_id = serializers.UUIDField()
    product_id = serializers.UUIDField()
    price_npr = serializers.FloatField()
    source_type = serializers.ChoiceField(choices=SOURCE_TYPES)
    submitted_by = serializers.UUIDField(required=False, allow_null=True)

    def validate_price_npr(self, value: float) -> float:
        _require_finite(value, "price_npr")
        if value <= 0:
            raise serializers.ValidationError("price_npr must be greater than zero")
        return value


# --- Ingest -----------------------------------------------------------------
class IngestItemSerializer(serializers.Serializer):
    raw_name = serializers.CharField()
    normalized_name = serializers.CharField()
    brand = serializers.CharField(allow_null=True)
    unit_value = serializers.FloatField(allow_null=True)
    unit_type = serializers.CharField(allow_null=True)
    qty = serializers.FloatField()
    price_npr = serializers.FloatField()
    suggested_product_id = serializers.CharField(allow_null=True)
    similarity = serializers.FloatField(allow_null=True)
    confidence = serializers.FloatField()
    needs_review = serializers.BooleanField()


class IngestJobSerializer(serializers.Serializer):
    """Serializes an ``IngestionJob`` model instance to the API job shape."""

    job_id = serializers.CharField(source="id")
    status = serializers.CharField()
    input_type = serializers.CharField()
    items = serializers.SerializerMethodField()
    error_message = serializers.CharField(allow_null=True)

    def get_items(self, job: Any) -> list[dict[str, Any]]:
        return IngestItemSerializer(job.raw_extracted_json or [], many=True).data


class IngestVoiceFormSerializer(serializers.Serializer):
    shop_id = serializers.UUIDField(required=False, allow_null=True)


class IngestImageFormSerializer(serializers.Serializer):
    input_type = serializers.ChoiceField(
        choices=IMAGE_INPUT_TYPES, required=False, default="receipt_photo"
    )
    shop_id = serializers.UUIDField(required=False, allow_null=True)


class ConfirmResolutionSerializer(serializers.Serializer):
    item_index = serializers.IntegerField(min_value=0)
    canonical_product_id = serializers.UUIDField()


class ConfirmRequestSerializer(serializers.Serializer):
    resolutions = ConfirmResolutionSerializer(many=True, required=False, default=list)
    # Optional when the job already references a shop; required to commit a job
    # that was uploaded without shop_id (and must then match an existing shop).
    shop_id = serializers.UUIDField(required=False, allow_null=True)
