"""Deterministic synthetic pilot catalog: 150 staples, 10 Lalitpur shops.

No database or network required. ``catalog/pilot_seed.json`` caches the stable
UUIDv7 product/shop identifiers; prices are derived from those IDs so
re-running the seed converges to the same rows.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

SEED_CACHE_PATH = Path(__file__).with_name("pilot_seed.json")


@dataclass(frozen=True)
class SeedData:
    products: list[dict]
    shops: list[dict]
    prices: list[dict]


def deterministic_price(shop_id: str, product_id: str) -> float:
    """Reproducible synthetic price derived from the two stable seed UUIDs."""
    digest = hashlib.sha256(f"{shop_id}:{product_id}".encode("utf-8")).digest()
    fraction = int.from_bytes(digest[:8], "big") / 2**64
    return round(30.0 + fraction * 450.0, 2)


def build_seed_data(count: int = 150) -> SeedData:
    """Build deterministic synthetic products, shops and prices without a database."""
    if not SEED_CACHE_PATH.exists():
        raise RuntimeError(f"missing seed cache: {SEED_CACHE_PATH}")
    cached = json.loads(SEED_CACHE_PATH.read_text(encoding="utf-8"))
    products = [dict(product) for product in cached["products"]][:count]
    shops = [dict(shop) for shop in cached["shops"]]
    if len(products) != count:
        raise RuntimeError(f"seed catalog has only {len(products)} products")
    prices = [
        {
            "shop_id": shop["id"],
            "product_id": product["id"],
            "price_npr": deterministic_price(shop["id"], product["id"]),
            "source_type": "merchant_manual",
        }
        for shop in shops
        for product in products
    ]
    return SeedData(products=products, shops=shops, prices=prices)
