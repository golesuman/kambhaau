"""Shared deterministic fixtures: real rows in the SQLite test DB, no external services.

Pure domain tests (optimizer, scoring) use the unsaved model-instance helpers
``product`` / ``shop`` / ``price`` and need no database. API and manager tests
use ``make_product`` / ``make_shop`` / ``make_price`` / ``make_user`` with
``pytest.mark.django_db``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from catalog.models import CanonicalProduct, Shop, ShopPrice, User
from services.optimizer import Point, RouteResult, haversine_route_km
from services.search_cache import search_cache

DEFAULT_VERIFIED_AT = datetime(2026, 12, 18, tzinfo=timezone.utc)


def fixed_route(waypoints: Sequence[Point]) -> RouteResult:
    return RouteResult(km=haversine_route_km(waypoints), source="osrm")


def fallback_route_fn(waypoints: Sequence[Point]) -> RouteResult:
    return RouteResult(km=haversine_route_km(waypoints), source="haversine_fallback")


# --- Unsaved model instances for pure domain tests (no DB) -------------------
def product(
    product_id: str = "p1",
    name: str = "Rice",
    aliases: tuple[str, ...] = (),
    *,
    name_ne: str | None = None,
    brand: str | None = None,
    category: str = "staples",
    unit_value: float = 1.0,
    unit_type: str = "kg",
) -> CanonicalProduct:
    return CanonicalProduct(
        id=product_id,
        name_en=name,
        name_ne=name if name_ne is None else name_ne,
        brand=brand,
        category=category,
        unit_value=unit_value,
        unit_type=unit_type,
        aliases=list(aliases),
    )


def shop(
    shop_id: str = "s1",
    lat: float = 27.671,
    lng: float = 85.321,
    *,
    name: str | None = None,
    ward_or_area: str = "Lalitpur",
    is_verified_merchant: bool = True,
) -> Shop:
    return Shop(
        id=shop_id,
        name=name or f"Shop {shop_id[-4:]}",
        ward_or_area=ward_or_area,
        lat=lat,
        lng=lng,
        is_verified_merchant=is_verified_merchant,
        is_active=True,
    )


def price(
    shop_id: str,
    product_id: str,
    amount: float,
    verified_at: datetime | None = None,
    *,
    in_stock: bool = True,
) -> ShopPrice:
    return ShopPrice(
        shop_id=shop_id,
        product_id=product_id,
        price_npr=amount,
        verified_at=verified_at or DEFAULT_VERIFIED_AT,
        in_stock=in_stock,
        source_type="merchant_manual",
    )


# --- Persisted rows for DB/API tests (pytest-django) -------------------------
def make_product(
    name: str = "Jeera Masino Rice",
    *,
    name_ne: str | None = "जीरा मसिनो चामल",
    aliases: Sequence[str] | None = None,
    brand: str | None = None,
    category: str = "rice_grains",
    unit_value: str | float = "1.000",
    unit_type: str = "kg",
) -> CanonicalProduct:
    return CanonicalProduct.objects.create(
        name_en=name,
        name_ne=name_ne,
        aliases=list(aliases) if aliases is not None else ["chaamal", "chamal", "चामल"],
        brand=brand,
        category=category,
        unit_value=Decimal(str(unit_value)),
        unit_type=unit_type,
    )


def make_shop(
    name: str = "Near Store",
    lat: float = 27.671,
    lng: float = 85.321,
    *,
    ward_or_area: str | None = "Lalitpur",
    is_verified_merchant: bool = True,
    is_active: bool = True,
    owner: User | None = None,
) -> Shop:
    return Shop.objects.create(
        name=name,
        ward_or_area=ward_or_area,
        lat=lat,
        lng=lng,
        is_verified_merchant=is_verified_merchant,
        is_active=is_active,
        owner=owner,
    )


def make_price(
    shop_row: Shop,
    product_row: CanonicalProduct,
    amount: str | float,
    *,
    verified_at: datetime | None = None,
    in_stock: bool = True,
    source_type: str = "merchant_manual",
    submitted_by: User | None = None,
    confidence_score: str | float = "1.00",
) -> ShopPrice:
    return ShopPrice.objects.create(
        shop=shop_row,
        product=product_row,
        price_npr=Decimal(str(amount)),
        in_stock=in_stock,
        source_type=source_type,
        submitted_by=submitted_by,
        confidence_score=Decimal(str(confidence_score)),
        verified_at=verified_at or DEFAULT_VERIFIED_AT,
    )


def make_user(
    phone: str = "9800000000",
    *,
    role: str = "shopper",
    trust_score: int = 10,
) -> User:
    return User.objects.create(
        phone_number=phone, role=role, trust_score=trust_score
    )


@pytest.fixture(autouse=True)
def _isolate_in_process_state():
    # Jobs now live in the database (rolled back per django_db test); only the
    # in-process search cache needs explicit resetting between tests.
    search_cache.clear()
    yield
    search_cache.clear()


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 12, 19, tzinfo=timezone.utc)


@pytest.fixture
def client() -> APIClient:
    return APIClient()


# --- Uniform /api/v1 response envelope helpers ------------------------------
ENVELOPE_KEYS = {"success", "data", "error", "meta"}


def envelope(response) -> dict:
    """Assert the four-key envelope shape and return the parsed payload."""
    payload = response.json()
    assert isinstance(payload, dict), payload
    assert set(payload) == ENVELOPE_KEYS, payload
    assert isinstance(payload["meta"], dict)
    if payload["success"] is True:
        assert payload["error"] is None
        assert "data" in payload
    else:
        assert payload["success"] is False
        assert payload["data"] is None
        error = payload["error"]
        assert isinstance(error, dict) and set(error) == {"code", "message", "details"}
        assert isinstance(error["code"], str) and error["code"]
        assert isinstance(error["message"], str) and error["message"]
        assert isinstance(error["details"], list)
        assert all(
            isinstance(detail, dict) and set(detail) == {"field", "reason"}
            for detail in error["details"]
        )
    return payload


def success_data(response, *, status_code: int | None = None):
    """Return ``data`` after asserting a success envelope (and optional status)."""
    if status_code is not None:
        assert response.status_code == status_code, response.content
    payload = envelope(response)
    assert payload["success"] is True, payload
    assert payload["error"] is None
    assert payload["meta"] == {}
    return payload["data"]


def error_data(response, *, status_code: int | None = None) -> dict:
    """Return ``error`` after asserting an error envelope (and optional status)."""
    if status_code is not None:
        assert response.status_code == status_code, response.content
    payload = envelope(response)
    assert payload["success"] is False
    assert payload["data"] is None
    assert payload["meta"] == {}
    return payload["error"]
