"""Management command: load the deterministic synthetic pilot dataset."""

from __future__ import annotations

from decimal import Decimal

from django.core.management.base import BaseCommand, CommandParser
from django.db import transaction
from django.utils import timezone

from catalog.models import CanonicalProduct, Shop, ShopPrice
from catalog.seed_data import SeedData, build_seed_data


class Command(BaseCommand):
    help = (
        "Load the synthetic pilot catalog (150 staples, 10 shops, 1500 prices). "
        "Idempotent: re-running upserts the same UUIDv7 rows."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the dataset counts without touching the database.",
        )
        parser.add_argument(
            "--count",
            type=int,
            default=150,
            help="Number of products to load (default 150).",
        )

    def handle(self, *args: object, **options: object) -> None:
        data = build_seed_data(count=int(options["count"]))
        if options["dry_run"]:
            self.stdout.write(
                f"Dry run: would seed {len(data.products)} staples, "
                f"{len(data.shops)} shops, {len(data.prices)} prices "
                "(synthetic, demo only); no database writes performed."
            )
            return
        self.stdout.write(
            f"Seeded {len(data.products)} staples, {len(data.shops)} shops, "
            f"{len(data.prices)} prices (synthetic, demo only)."
        )
        with transaction.atomic(using="default"):
            self._upsert_products(data)
            self._upsert_shops(data)
            self._upsert_prices(data)
        self.stdout.write("Upserted the pilot dataset.")

    @staticmethod
    def _upsert_products(data: SeedData) -> list[object]:
        products = [
            CanonicalProduct(
                id=product["id"],
                name_en=product["name_en"],
                name_ne=product["name_ne"],
                aliases=list(product["aliases"]),
                brand=product.get("brand"),
                category=product["category"],
                unit_value=Decimal(str(product["unit_value"])),
                unit_type=product["unit_type"],
            )
            for product in data.products
        ]
        return CanonicalProduct.objects.using("default").bulk_create(
            products,
            batch_size=200,
            update_conflicts=True,
            unique_fields=["id"],
            update_fields=[
                "name_en",
                "name_ne",
                "aliases",
                "brand",
                "category",
                "unit_value",
                "unit_type",
            ],
        )

    @staticmethod
    def _upsert_shops(data: SeedData) -> list[object]:
        shops = [
            Shop(
                id=shop["id"],
                name=shop["name"],
                ward_or_area=shop["ward_or_area"],
                lat=shop["lat"],
                lng=shop["lng"],
                is_verified_merchant=False,
                is_active=True,
            )
            for shop in data.shops
        ]
        return Shop.objects.using("default").bulk_create(
            shops,
            batch_size=100,
            update_conflicts=True,
            unique_fields=["id"],
            update_fields=["name", "ward_or_area", "lat", "lng", "is_active"],
        )

    @staticmethod
    def _upsert_prices(data: SeedData) -> list[object]:
        now = timezone.now()
        prices = [
            ShopPrice(
                shop_id=price["shop_id"],
                product_id=price["product_id"],
                price_npr=Decimal(str(price["price_npr"])),
                source_type=price["source_type"],
                in_stock=True,
                verified_at=now,
            )
            for price in data.prices
        ]
        return ShopPrice.objects.using("default").bulk_create(
            prices,
            batch_size=500,
            update_conflicts=True,
            unique_fields=["shop", "product"],
            update_fields=["price_npr", "source_type", "in_stock", "verified_at"],
        )
