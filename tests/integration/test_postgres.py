"""Real-PostgreSQL integration tests (schema objects, search, PostGIS, optimizer, seed).

Run only with ``POSTGRES_HOST`` (or ``INTEGRATION_DB=1``) and
``DJANGO_SETTINGS_MODULE=config.settings.integration``; skipped otherwise.
This module is primary-only: an autouse fixture disables the replica router so it
behaves the same whether or not ``POSTGRES_REPLICA_HOST`` is configured.
"""

from __future__ import annotations

import io
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from catalog.models import CanonicalProduct, PriceHistory, Shop, ShopPrice
from services.optimizer import (
    BasketItemRequest,
    BasketRequest,
    fallback_route,
    optimize_basket,
)
from tests.integration import integration_skip_reason

_SKIP_REASON = integration_skip_reason()
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or ""),
    pytest.mark.django_db,
]


@pytest.fixture(autouse=True)
def _force_primary_reads(settings):
    """Keep this primary-only module independent of replica env/routing."""
    settings.DATABASE_ROUTERS = []


def _product(
    name: str,
    *,
    name_ne: str | None = None,
    aliases: list[str] | None = None,
    category: str = "staples",
    unit_type: str = "kg",
) -> CanonicalProduct:
    return CanonicalProduct.objects.create(
        name_en=name,
        name_ne=name_ne,
        aliases=list(aliases or []),
        brand=None,
        category=category,
        unit_value=Decimal("1.000"),
        unit_type=unit_type,
    )


def _shop(name: str, lat: float, lng: float, **kwargs: object) -> Shop:
    return Shop.objects.create(
        name=name,
        ward_or_area=kwargs.get("ward_or_area", "Lalitpur"),
        lat=lat,
        lng=lng,
        is_active=kwargs.get("is_active", True),
    )


def test_postgres_schema_objects_present() -> None:
    """PostgreSQL-only objects exist: extensions, generated/vector columns, indexes, trigger."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT extname FROM pg_extension")
        extensions = {row[0] for row in cursor.fetchall()}
        assert {"postgis", "pg_trgm", "vector", "uuid-ossp", "pg_uuidv7"} <= extensions

        tables = [
            "users",
            "shops",
            "canonical_products",
            "shop_prices",
            "price_history",
            "ingestion_jobs",
        ]
        cursor.execute(
            "SELECT table_name, column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'id' "
            "AND table_name = ANY(%s)",
            [tables],
        )
        id_defaults = dict(cursor.fetchall())
        assert set(id_defaults) == set(tables)
        for table in tables:
            assert "uuid_generate_v7()" in (id_defaults[table] or ""), table

        cursor.execute(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attgenerated "
            "FROM pg_attribute a "
            "WHERE a.attrelid = 'canonical_products'::regclass "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "AND a.attname IN ('search_tsv', 'search_embedding')"
        )
        columns = {row[0]: (row[1], row[2]) for row in cursor.fetchall()}
        assert columns["search_tsv"] == ("tsvector", "s")  # STORED generated column
        assert columns["search_embedding"][0] == "vector(768)"

        cursor.execute(
            "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
            "WHERE attrelid = 'shops'::regclass AND attname = 'location'"
        )
        assert cursor.fetchone()[0] == "geography(Point,4326)"

        cursor.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = current_schema()"
        )
        indexes = {name: definition for name, definition in cursor.fetchall()}
        expected = {
            "idx_shops_location",
            "idx_shops_active",
            "idx_products_tsv",
            "idx_products_name_trgm",
            "idx_products_name_ne_trgm",
            "idx_canonical_products_name_en",
            "idx_products_aliases_trgm",
            "idx_products_embedding",
            "idx_shop_prices_product",
            "idx_shop_prices_shop",
            "idx_shop_prices_verified_at",
            "idx_shop_prices_shop_product",
            "idx_price_history_lookup",
            "idx_ingestion_jobs_user",
        }
        assert expected <= set(indexes)
        assert "USING gist" in indexes["idx_shops_location"]
        assert "USING gin" in indexes["idx_products_tsv"]
        for name in ("idx_products_name_trgm", "idx_products_name_ne_trgm"):
            assert "USING gin" in indexes[name] and "gin_trgm_ops" in indexes[name]
        assert "kambhaau_alias_text" in indexes["idx_products_aliases_trgm"]
        assert "gin_trgm_ops" in indexes["idx_products_aliases_trgm"]
        assert "USING hnsw" in indexes["idx_products_embedding"]
        assert "vector_cosine_ops" in indexes["idx_products_embedding"]
        assert "INCLUDE (price_npr, verified_at)" in indexes["idx_shop_prices_shop_product"]
        assert "WHERE" in indexes["idx_shop_prices_shop_product"]
        assert "in_stock" in indexes["idx_shop_prices_shop_product"]
        assert "WHERE" in indexes["idx_shop_prices_product"]
        assert "WHERE" in indexes["idx_shops_active"]

        cursor.execute(
            "SELECT tgname FROM pg_trigger "
            "WHERE tgrelid = 'shops'::regclass AND NOT tgisinternal"
        )
        assert "trg_shops_location" in {row[0] for row in cursor.fetchall()}


def test_kambhaau_alias_text_handles_arrays_scalars_and_null() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT kambhaau_alias_text(%s::jsonb), kambhaau_alias_text(%s::jsonb), "
            "kambhaau_alias_text(%s::jsonb), kambhaau_alias_text(%s::jsonb), "
            "kambhaau_alias_text(%s::jsonb), kambhaau_alias_text(%s::jsonb)",
            ['["chaamal", "chamal", "चामल"]', '"scalar"', "null", "42", "{}", "[]"],
        )
        values = cursor.fetchone()
    assert values == ("chaamal chamal चामल", "", "", "", "", "")

    # Scalar (non-array) aliases must not error the generated column/index.
    product = CanonicalProduct.objects.create(
        name_en="Scalar Alias Product",
        name_ne=None,
        aliases="not-a-list",
        brand=None,
        category="staples",
        unit_value=Decimal("1.000"),
        unit_type="kg",
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT search_tsv::text FROM canonical_products WHERE id = %s",
            [product.id],
        )
        tsv = cursor.fetchone()[0]
    assert "scalar" in tsv and "product" in tsv


def test_prefix_and_trigram_search_on_postgres() -> None:
    _product(
        "Jeera Masino Rice",
        name_ne="जीरा मसिनो चामल",
        aliases=["jeera masino", "jeera rice", "chaamal", "chamal", "चामल"],
        category="rice_grains",
    )
    _product(
        "Wai Wai Noodles",
        name_ne="वाई वाई चाउचाउ",
        aliases=["wai wai", "waiwai", "चाउचाउ"],
        category="noodles",
        unit_type="pack",
    )
    _product(
        "Mustard Oil",
        name_ne="तोरीको तेल",
        aliases=["tori ko tel"],
        category="oils",
        unit_type="l",
    )

    # Prefix tsquery path: no trigram fallback SQL needed.
    for query in ("chaamal", "chamal", "चामल", "jeera masino"):
        with CaptureQueriesContext(connection) as queries:
            ranked = CanonicalProduct.objects.search_ranked(query, 20)
        names = [product.name_en for _score, product in ranked]
        assert "Jeera Masino Rice" in names, (query, names)
        sql = "\n".join(entry["sql"] for entry in queries.captured_queries)
        assert "to_tsquery" in sql, query
        assert "websearch_to_tsquery" not in sql, query

    # Prefix miss ("nudles" typo) → pg_trgm `%` fallback SQL finds the product.
    with CaptureQueriesContext(connection) as queries:
        ranked = CanonicalProduct.objects.search_ranked("wai wai nudles", 20)
    names = [product.name_en for _score, product in ranked]
    assert "Wai Wai Noodles" in names, names
    sql = "\n".join(entry["sql"] for entry in queries.captured_queries)
    assert "websearch_to_tsquery" in sql


def test_postgis_nearby_and_location_trigger() -> None:
    near = _shop("Near Store", 27.671, 85.321, ward_or_area="Jawalakhel")
    middle = _shop("Middle Store", 27.68, 85.33, ward_or_area="Pulchowk")
    far = _shop("Far Store", 27.75, 85.40, ward_or_area="Satdobato")
    inactive = _shop("Inactive Store", 27.671, 85.321, is_active=False)

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT ST_Y(location::geometry), ST_X(location::geometry), "
            "ST_SRID(location::geometry) FROM shops WHERE id = %s",
            [near.id],
        )
        lat, lng, srid = cursor.fetchone()
    assert float(lat) == pytest.approx(27.671)
    assert float(lng) == pytest.approx(85.321)
    assert srid == 4326

    # Updating lat/lng keeps location in sync through the trigger.
    Shop.objects.filter(pk=middle.pk).update(lat=27.675, lng=85.325)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT ST_Y(location::geometry), ST_X(location::geometry) "
            "FROM shops WHERE id = %s",
            [middle.id],
        )
        moved_lat, moved_lng = cursor.fetchone()
    assert float(moved_lat) == pytest.approx(27.675)
    assert float(moved_lng) == pytest.approx(85.325)

    with CaptureQueriesContext(connection) as queries:
        shops = Shop.objects.active().nearby(27.67, 85.32, 3.0)
    assert [shop.name for shop in shops] == ["Near Store", "Middle Store"]
    assert shops[0].distance_km < shops[1].distance_km
    assert shops[0].distance_km == pytest.approx(0.16, abs=0.05)
    assert str(far.id) not in {str(shop.id) for shop in shops}
    assert str(inactive.id) not in {str(shop.id) for shop in shops}
    sql = "\n".join(entry["sql"] for entry in queries.captured_queries)
    assert "ST_DWithin" in sql and "ST_Distance" in sql


def test_basket_optimize_through_postgres() -> None:
    rice = _product("Rice")
    oil = _product("Oil")
    shop_a = _shop("Shop A", 27.671, 85.321)
    shop_b = _shop("Shop B", 27.672, 85.322)
    ShopPrice.objects.bulk_upsert_with_history(
        [
            {
                "shop_id": str(shop_a.id),
                "product_id": str(rice.id),
                "price_npr": 100.0,
                "source_type": "merchant_manual",
            },
            {
                "shop_id": str(shop_a.id),
                "product_id": str(oil.id),
                "price_npr": 400.0,
                "source_type": "merchant_manual",
            },
            {
                "shop_id": str(shop_b.id),
                "product_id": str(rice.id),
                "price_npr": 400.0,
                "source_type": "merchant_manual",
            },
            {
                "shop_id": str(shop_b.id),
                "product_id": str(oil.id),
                "price_npr": 100.0,
                "source_type": "merchant_manual",
            },
        ]
    )
    payload = BasketRequest(
        user_lat=27.67,
        user_lng=85.32,
        radius_km=3.0,
        travel_mode="motorbike",
        allow_split_stops=True,
        items=(
            BasketItemRequest(product_id=str(rice.id), qty=1),
            BasketItemRequest(product_id=str(oil.id), qty=1),
        ),
    )
    shops = Shop.objects.active().nearby(27.67, 85.32, 3.0)
    products = CanonicalProduct.objects.by_ids(
        [str(rice.id), str(oil.id)]
    ).execute_or_fallback()
    prices = ShopPrice.objects.for_basket(
        product_ids=[str(rice.id), str(oil.id)],
        shop_ids=[shop.id for shop in shops],
    ).execute_or_fallback()

    result = optimize_basket(
        payload,
        shops,
        {str(product.id): product for product in products},
        prices,
        fallback_route,
    )

    assert result.count == 2
    totals = [option.total_landed_cost_npr for option in result.results]
    assert totals == sorted(totals)
    assert result.best_split is not None
    assert result.best_split.item_subtotal == 200.0
    assert result.best_split.savings_npr > 0
    assert result.best_split.total_landed_cost_npr < result.results[0].total_landed_cost_npr
    assert PriceHistory.objects.for_shop_product(shop_a.id, rice.id).count() == 1
    assert PriceHistory.objects.for_shop_product(shop_b.id, oil.id).count() == 1


def test_seed_staples_real_run_and_api_reads(client) -> None:
    first = io.StringIO()
    call_command("seed_staples", stdout=first)
    assert "Seeded 150 staples, 10 shops, 1500 prices" in first.getvalue()
    assert CanonicalProduct.objects.count() == 150
    assert Shop.objects.count() == 10
    assert ShopPrice.objects.count() == 1500

    second = io.StringIO()
    call_command("seed_staples", stdout=second)
    assert "Seeded 150 staples, 10 shops, 1500 prices" in second.getvalue()
    assert CanonicalProduct.objects.count() == 150
    assert Shop.objects.count() == 10
    assert ShopPrice.objects.count() == 1500

    search = client.get(
        "/api/v1/search",
        {"q": "chaamal", "lat": 27.67, "lng": 85.32, "radius_km": 3.0, "limit": 10},
    )
    assert search.status_code == 200
    search_payload = search.json()
    assert search_payload["success"] is True
    assert search_payload["error"] is None
    assert search_payload["meta"] == {}
    results = search_payload["data"]["results"]
    assert results[0]["score"] >= 0.25
    rice_result = next(
        result for result in results if result["name_en"] == "Jeera Masino Rice"
    )
    assert rice_result["min_nearby_price_npr"] is not None

    nearby = client.get(
        "/api/v1/shops/nearby", {"lat": 27.67, "lng": 85.32, "radius_km": 3.0}
    )
    assert nearby.status_code == 200
    nearby_payload = nearby.json()
    assert nearby_payload["success"] is True
    assert nearby_payload["error"] is None
    assert nearby_payload["meta"] == {}
    shops = nearby_payload["data"]["shops"]
    assert len(shops) >= 3
    distances = [shop["distance_km"] for shop in shops]
    assert distances == sorted(distances)
    assert any(shop["name"] == "Jawalakhel Supermarket" for shop in shops)
