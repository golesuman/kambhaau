"""Synthetic pilot dataset and seed_staples command tests."""

from __future__ import annotations

import io
import uuid
from decimal import Decimal

import pytest
from django.core.management import call_command

from catalog.models import CanonicalProduct, Shop, ShopPrice
from catalog.seed_data import build_seed_data, deterministic_price


def test_seed_has_expected_pilot_shape() -> None:
    data = build_seed_data()
    assert len(data.products) == 150
    assert len(data.shops) == 10
    assert len(data.prices) == 1500
    assert all(uuid.UUID(item["id"]).version == 7 for item in data.products)
    assert all(uuid.UUID(shop["id"]).version == 7 for shop in data.shops)
    areas = {shop["ward_or_area"] for shop in data.shops}
    assert {"Jawalakhel", "Kumaripati", "Lagankhel", "Satdobato"} <= areas
    assert all(price["price_npr"] > 0 for price in data.prices)
    assert all(price["source_type"] == "merchant_manual" for price in data.prices)


def test_seed_ids_and_prices_are_stable_across_runs() -> None:
    first = build_seed_data()
    second = build_seed_data()
    assert [item["id"] for item in first.products] == [
        item["id"] for item in second.products
    ]
    assert [item["id"] for item in first.shops] == [item["id"] for item in second.shops]
    assert [
        (item["shop_id"], item["product_id"], item["price_npr"])
        for item in first.prices
    ] == [
        (item["shop_id"], item["product_id"], item["price_npr"])
        for item in second.prices
    ]
    sample = first.prices[0]
    assert sample["price_npr"] == deterministic_price(
        sample["shop_id"], sample["product_id"]
    )
    assert build_seed_data(count=10).products == first.products[:10]


def test_chaamal_aliases_exist_in_seed_cache() -> None:
    data = build_seed_data()
    rice = next(
        item
        for item in data.products
        if item["name_en"] == "Jeera Masino Rice" and item["unit_value"] == 1.0
    )
    assert {"chaamal", "chamal", "चामल", "jeera masino"} <= set(rice["aliases"])


@pytest.mark.django_db
def test_seed_dry_run_prints_counts_without_writing() -> None:
    out = io.StringIO()
    call_command("seed_staples", "--dry-run", stdout=out)
    text = out.getvalue()
    assert "Dry run: would seed 150 staples" in text
    assert "10 shops" in text
    assert "1500 prices" in text
    assert "no database writes performed" in text
    assert "Seeded " not in text
    assert CanonicalProduct.objects.count() == 0
    assert Shop.objects.count() == 0
    assert ShopPrice.objects.count() == 0


@pytest.mark.django_db
def test_seed_command_is_idempotent() -> None:
    first = io.StringIO()
    call_command("seed_staples", stdout=first)
    assert "Upserted the pilot dataset" in first.getvalue()
    assert CanonicalProduct.objects.count() == 150
    assert Shop.objects.count() == 10
    assert ShopPrice.objects.count() == 1500

    second = io.StringIO()
    call_command("seed_staples", stdout=second)
    assert CanonicalProduct.objects.count() == 150
    assert Shop.objects.count() == 10
    assert ShopPrice.objects.count() == 1500

    rice = CanonicalProduct.objects.get(
        name_en="Jeera Masino Rice", unit_value=Decimal("1.000")
    )
    assert "chaamal" in rice.aliases
    assert Shop.objects.filter(ward_or_area="Jawalakhel").count() == 2
    seeded = ShopPrice.objects.select_related("shop", "product").first()
    assert seeded is not None
    assert seeded.in_stock is True
    assert seeded.source_type == "merchant_manual"
    assert seeded.price_npr == Decimal(
        str(deterministic_price(str(seeded.shop_id), str(seeded.product_id)))
    )
