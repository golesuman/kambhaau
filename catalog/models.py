"""Django ORM models mirroring the KamBhaau DDL (technical spec section 3).

Portable fields live in migration 0001 so SQLite tests migrate cleanly.
PostgreSQL-only objects are added by migration 0002 (vendor-guarded):

- ``users``/``shops``/... primary-key defaults ``uuid_generate_v7()``
- ``shops.location GEOGRAPHY(Point, 4326)`` synced from ``lat``/``lng`` by trigger
  plus the ``idx_shops_location`` GIST index
- ``canonical_products.search_tsv`` generated tsvector column with GIN indexes
- ``canonical_products.search_embedding VECTOR(768)`` with the HNSW index
  (pgvector has no Django-native field, so it is not a Django field; the column
  is a documented placeholder for phase-2 embeddings)
- covering partial index ``idx_shop_prices_shop_product`` (INCLUDE)
"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import Q

from catalog.ids import new_uuid
from catalog.managers import (
    CanonicalProductQuerySet,
    IngestionJobQuerySet,
    PriceHistoryQuerySet,
    ShopPriceQuerySet,
    ShopQuerySet,
    UserQuerySet,
)

ROLE_CHOICES = [("shopper", "shopper"), ("merchant", "merchant"), ("admin", "admin")]
UNIT_TYPE_CHOICES = [
    ("kg", "kg"),
    ("g", "g"),
    ("l", "l"),
    ("ml", "ml"),
    ("pcs", "pcs"),
    ("pack", "pack"),
]
SOURCE_TYPE_CHOICES = [
    ("merchant_manual", "merchant_manual"),
    ("merchant_voice", "merchant_voice"),
    ("merchant_ocr", "merchant_ocr"),
    ("crowd_receipt", "crowd_receipt"),
    ("crowd_manual", "crowd_manual"),
]
INPUT_TYPE_CHOICES = [
    ("voice", "voice"),
    ("receipt_photo", "receipt_photo"),
    ("shelf_photo", "shelf_photo"),
    ("shopping_list_photo", "shopping_list_photo"),
]
JOB_STATUS_CHOICES = [
    ("pending", "pending"),
    ("processing", "processing"),
    ("needs_review", "needs_review"),
    ("completed", "completed"),
    ("failed", "failed"),
]


class User(models.Model):
    id = models.UUIDField(primary_key=True, default=new_uuid, editable=False)
    phone_number = models.CharField(max_length=20, unique=True)
    full_name = models.CharField(max_length=120, null=True, blank=True)
    role = models.CharField(max_length=20, choices=ROLE_CHOICES)
    trust_score = models.IntegerField(default=10)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = UserQuerySet.as_manager()

    class Meta:
        db_table = "users"
        constraints = [
            models.CheckConstraint(
                condition=Q(role__in=["shopper", "merchant", "admin"]),
                name="ck_users_role",
            ),
        ]

    def __str__(self) -> str:
        return self.phone_number


class Shop(models.Model):
    id = models.UUIDField(primary_key=True, default=new_uuid, editable=False)
    owner = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="shops",
    )
    name = models.CharField(max_length=150)
    ward_or_area = models.CharField(max_length=100, null=True, blank=True)
    lat = models.FloatField()
    lng = models.FloatField()
    is_verified_merchant = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ShopQuerySet.as_manager()

    class Meta:
        db_table = "shops"
        constraints = [
            models.CheckConstraint(
                condition=Q(lat__gte=-90.0) & Q(lat__lte=90.0),
                name="ck_shops_lat",
            ),
            models.CheckConstraint(
                condition=Q(lng__gte=-180.0) & Q(lng__lte=180.0),
                name="ck_shops_lng",
            ),
        ]
        indexes = [
            models.Index(
                fields=["is_active"],
                name="idx_shops_active",
                condition=Q(is_active=True),
            ),
        ]

    def __str__(self) -> str:
        return self.name


class CanonicalProduct(models.Model):
    id = models.UUIDField(primary_key=True, default=new_uuid, editable=False)
    name_en = models.CharField(max_length=200)
    name_ne = models.CharField(max_length=200, null=True, blank=True)
    # JSONField (JSONB on PostgreSQL) keeps the model portable to SQLite tests;
    # migration 0002 indexes kambhaau_alias_text(aliases) with pg_trgm.
    aliases = models.JSONField(default=list, blank=True)
    brand = models.CharField(max_length=100, null=True, blank=True)
    category = models.CharField(max_length=80)
    unit_value = models.DecimalField(max_digits=10, decimal_places=3)
    unit_type = models.CharField(max_length=20, choices=UNIT_TYPE_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = CanonicalProductQuerySet.as_manager()

    class Meta:
        db_table = "canonical_products"
        constraints = [
            models.CheckConstraint(
                condition=Q(unit_value__gt=0),
                name="ck_products_unit_value",
            ),
            models.CheckConstraint(
                condition=Q(unit_type__in=["kg", "g", "l", "ml", "pcs", "pack"]),
                name="ck_products_unit_type",
            ),
        ]
        indexes = [
            models.Index(fields=["name_en"], name="idx_canonical_products_name_en"),
        ]

    def __str__(self) -> str:
        return self.name_en


class ShopPrice(models.Model):
    id = models.UUIDField(primary_key=True, default=new_uuid, editable=False)
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="prices")
    product = models.ForeignKey(
        CanonicalProduct, on_delete=models.CASCADE, related_name="prices"
    )
    price_npr = models.DecimalField(max_digits=10, decimal_places=2)
    in_stock = models.BooleanField(default=True)
    source_type = models.CharField(max_length=30, choices=SOURCE_TYPE_CHOICES)
    submitted_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="submitted_prices",
    )
    confidence_score = models.DecimalField(
        max_digits=3, decimal_places=2, default=Decimal("1.00")
    )
    verified_at = models.DateTimeField()

    objects = ShopPriceQuerySet.as_manager()

    class Meta:
        db_table = "shop_prices"
        constraints = [
            models.CheckConstraint(
                condition=Q(price_npr__gt=0), name="ck_shop_prices_price"
            ),
            models.CheckConstraint(
                condition=Q(
                    source_type__in=[
                        "merchant_manual",
                        "merchant_voice",
                        "merchant_ocr",
                        "crowd_receipt",
                        "crowd_manual",
                    ]
                ),
                name="ck_shop_prices_source_type",
            ),
            models.CheckConstraint(
                condition=Q(confidence_score__gte=0) & Q(confidence_score__lte=1),
                name="ck_shop_prices_confidence",
            ),
            models.UniqueConstraint(
                fields=["shop", "product"], name="uq_shop_prices_shop_product"
            ),
        ]
        indexes = [
            models.Index(
                fields=["product"],
                name="idx_shop_prices_product",
                condition=Q(in_stock=True),
            ),
            models.Index(fields=["shop"], name="idx_shop_prices_shop"),
            models.Index(fields=["-verified_at"], name="idx_shop_prices_verified_at"),
        ]


class PriceHistory(models.Model):
    id = models.UUIDField(primary_key=True, default=new_uuid, editable=False)
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="price_history")
    product = models.ForeignKey(
        CanonicalProduct, on_delete=models.CASCADE, related_name="price_history"
    )
    price_npr = models.DecimalField(max_digits=10, decimal_places=2)
    source_type = models.CharField(max_length=30, choices=SOURCE_TYPE_CHOICES)
    submitted_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="submitted_history",
    )
    recorded_at = models.DateTimeField()

    objects = PriceHistoryQuerySet.as_manager()

    class Meta:
        db_table = "price_history"
        constraints = [
            models.CheckConstraint(
                condition=Q(price_npr__gt=0), name="ck_price_history_price"
            ),
        ]
        indexes = [
            models.Index(
                fields=["shop", "product", "-recorded_at"],
                name="idx_price_history_lookup",
            ),
        ]


class IngestionJob(models.Model):
    id = models.UUIDField(primary_key=True, default=new_uuid, editable=False)
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="ingestion_jobs"
    )
    shop = models.ForeignKey(
        Shop,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="ingestion_jobs",
    )
    input_type = models.CharField(max_length=20, choices=INPUT_TYPE_CHOICES)
    status = models.CharField(
        max_length=20, choices=JOB_STATUS_CHOICES, default="pending"
    )
    # Redacted extractor output (list of item dicts). Raw upload bytes are never persisted.
    raw_extracted_json = models.JSONField(null=True, blank=True)
    # Transient worker input: redacted, not-yet-validated candidate dicts staged
    # by the request process. Never exposed by the API; cleared when the worker
    # completes or fails the job.
    pending_input_json = models.JSONField(null=True, blank=True)
    error_message = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Set exactly once when confirmation commits prices; idempotency marker for replays.
    committed_at = models.DateTimeField(null=True, blank=True)

    objects = IngestionJobQuerySet.as_manager()

    class Meta:
        db_table = "ingestion_jobs"
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    input_type__in=[
                        "voice",
                        "receipt_photo",
                        "shelf_photo",
                        "shopping_list_photo",
                    ]
                ),
                name="ck_ingestion_jobs_input_type",
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=[
                        "pending",
                        "processing",
                        "needs_review",
                        "completed",
                        "failed",
                    ]
                ),
                name="ck_ingestion_jobs_status",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "-created_at"], name="idx_ingestion_jobs_user"
            ),
        ]
