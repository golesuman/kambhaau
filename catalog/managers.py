"""Custom QuerySets / Managers: all data access and fetch logic lives here.

Each model assigns ``objects = <Model>QuerySet.as_manager()`` so chains read
like Django: ``Shop.objects.active().nearby(lat, lng, radius)``,
``ShopPrice.objects.available().for_products(ids).lowest_per_product()``.

Read routing: querysets never hardcode an alias. In production the
``PrimaryReplicaRouter`` sends catalog read models to ``replica``; the helpers
here fall back once to the primary on connection errors (``OperationalError`` /
``InterfaceError``). Write helpers resolve their alias through
``router.db_for_write`` so they can never land on the replica.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Iterable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, TypeVar

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections, models, router, transaction
from django.db.models import F, Min
from django.db.utils import InterfaceError, OperationalError
from django.utils import timezone

logger = logging.getLogger(__name__)

T = TypeVar("T")
_TOKEN_RE = re.compile(r"[\w\u0900-\u097F]+", re.UNICODE)

PRODUCT_COLUMNS = "id, name_en, name_ne, brand, category, unit_value, unit_type, aliases"

# Prefix lookup hits idx_products_tsv; only a miss pays for the trigram union.
_PREFIX_SEARCH_SQL = f"""
    SELECT {PRODUCT_COLUMNS}
    FROM canonical_products
    WHERE search_tsv @@ to_tsquery('simple', %s)
    ORDER BY ts_rank(search_tsv, to_tsquery('simple', %s)) DESC, name_en ASC
    LIMIT %s
"""

# `%%` escapes the pg_trgm `%` operator for the driver (psycopg3 placeholders).
_TRIGRAM_SEARCH_SQL = f"""
    SELECT {PRODUCT_COLUMNS}
    FROM canonical_products
    WHERE name_en %% %s
       OR name_ne %% %s
       OR kambhaau_alias_text(aliases) %% %s
    ORDER BY ts_rank(search_tsv, websearch_to_tsquery('simple', %s)) DESC,
             name_en ASC
    LIMIT %s
"""


def prefix_tsquery(query: str) -> str | None:
    """Build a safe `simple` tsquery with prefix matching for autocomplete."""
    tokens = _TOKEN_RE.findall(query.casefold())[:8]
    if not tokens:
        return None
    return " & ".join(f"'{token}':*" for token in tokens)


def _as_uuid(value: str | uuid.UUID) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _optional_uuid(value: str | uuid.UUID | None) -> uuid.UUID | None:
    if value is None or value == "":
        return None
    return _as_uuid(value)


def _money_value(value: float | Decimal | str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _confidence_value(value: float | Decimal | str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _run_on_alias(alias: str, operation: Callable[[str], T]) -> T:
    """Run ``operation(alias)``; on a read connection failure retry on primary."""
    if alias == DEFAULT_DB_ALIAS:
        return operation(alias)
    try:
        return operation(alias)
    except (OperationalError, InterfaceError):
        logger.warning(
            "read failed on alias %s; retrying on primary", alias, exc_info=True
        )
        return operation(DEFAULT_DB_ALIAS)


class KambhaauQuerySet(models.QuerySet):
    """Shared helpers for replica-aware evaluation and primary-only writes."""

    def execute_or_fallback(self) -> list[Any]:
        """Evaluate on the router-chosen DB; retry once on primary on connection errors.

        When the alias is already the primary there is nothing to fall back to,
        so connection errors propagate instead of self-retrying.
        """
        alias = self.db
        if alias == DEFAULT_DB_ALIAS:
            return list(self)
        try:
            return list(self)
        except (OperationalError, InterfaceError):
            logger.warning(
                "read failed on alias %s; retrying on primary", alias, exc_info=True
            )
            return list(self.using(DEFAULT_DB_ALIAS))

    def _write_db(self) -> str:
        """Always resolve the write alias through the router.

        A chained ``.using("replica")`` is deliberately ignored for writes: the
        production router maps every write to the primary, and write helpers
        (``bulk_upsert_with_history``, ``register``, ``bump_trust``) must never
        touch a standby even if a caller chained a read alias.
        """
        return router.db_for_write(self.model) or DEFAULT_DB_ALIAS


class UserQuerySet(KambhaauQuerySet):
    def merchants(self) -> "UserQuerySet":
        return self.filter(role="merchant")

    def shoppers(self) -> "UserQuerySet":
        return self.filter(role="shopper")

    def bump_trust(self, user_id: str | uuid.UUID) -> int:
        """Terminal write: increment trust_score on the write database."""
        return (
            self.using(self._write_db())
            .filter(pk=_as_uuid(user_id))
            .update(trust_score=F("trust_score") + 1)
        )


class ShopQuerySet(KambhaauQuerySet):
    def active(self) -> "ShopQuerySet":
        return self.filter(is_active=True)

    def verified(self) -> "ShopQuerySet":
        return self.filter(is_verified_merchant=True)

    def nearby(self, lat: float, lng: float, radius_km: float) -> list[Any]:
        """Active shops within ``radius_km``, nearest first, each with ``distance_km``.

        Terminal by design: ordering by distance needs PostGIS on PostgreSQL
        (raw cursor on ``self.db`` with replica fallback), haversine in Python on
        SQLite (tests/local), or the optional Redis GEO read index.
        """
        queryset = self.active()
        if settings.GEO_BACKEND == "redis":
            hits = queryset._redis_nearby(lat, lng, radius_km)
            if hits:
                return hits
        if connections[DEFAULT_DB_ALIAS].vendor == "postgresql":
            return _run_on_alias(
                queryset.db,
                lambda alias: queryset._nearby_postgres(alias, lat, lng, radius_km),
            )
        return _run_on_alias(
            queryset.db,
            lambda alias: queryset._nearby_sqlite(alias, lat, lng, radius_km),
        )

    def _redis_nearby(self, lat: float, lng: float, radius_km: float) -> list[Any]:
        try:
            from services.geo import get_shop_geo_index

            hits = get_shop_geo_index().nearby(lat, lng, radius_km)
        except Exception:
            logger.warning(
                "redis geo lookup failed; falling back to postgis", exc_info=True
            )
            return []
        shops = []
        for hit in hits:
            shop = self.model(
                id=hit.id,
                name=hit.name,
                ward_or_area=hit.ward_or_area,
                lat=hit.lat,
                lng=hit.lng,
                is_verified_merchant=hit.is_verified_merchant,
                is_active=True,
            )
            shop.distance_km = hit.distance_km
            shops.append(shop)
        return shops

    def _nearby_postgres(
        self, alias: str, lat: float, lng: float, radius_km: float
    ) -> list[Any]:
        table = self.model._meta.db_table
        sql = f"""
            SELECT id, name, ward_or_area, lat, lng, is_verified_merchant,
                   ST_Distance(location, ST_MakePoint(%s, %s)::geography)
                       / 1000.0 AS distance_km
            FROM {table}
            WHERE is_active = TRUE
              AND ST_DWithin(
                  location, ST_MakePoint(%s, %s)::geography, %s
              )
            ORDER BY distance_km ASC, id ASC
        """
        with connections[alias].cursor() as cursor:
            cursor.execute(sql, [lng, lat, lng, lat, radius_km * 1000.0])
            rows = cursor.fetchall()
        shops = []
        for row in rows:
            shop = self.model(
                id=row[0],
                name=row[1],
                ward_or_area=row[2],
                lat=float(row[3]),
                lng=float(row[4]),
                is_verified_merchant=bool(row[5]),
                is_active=True,
            )
            shop.distance_km = float(row[6])
            shops.append(shop)
        return shops

    def _nearby_sqlite(
        self, alias: str, lat: float, lng: float, radius_km: float
    ) -> list[Any]:
        from services.optimizer import haversine_km

        found = []
        for shop in self.using(alias):
            distance = haversine_km((lat, lng), (shop.lat, shop.lng))
            if distance <= radius_km:
                shop.distance_km = round(distance, 3)
                found.append(shop)
        found.sort(key=lambda shop: (shop.distance_km, str(shop.id)))
        return found

    def register(
        self,
        *,
        name: str,
        ward_or_area: str | None,
        lat: float,
        lng: float,
        owner_id: str | uuid.UUID | None = None,
    ) -> Any:
        """Create a shop and enqueue ``shop.registered`` in one transaction.

        The optional Redis GEO index is updated asynchronously by the
        ``sync_shop_geo`` Celery task (dispatched by the outbox relay). In
        local/test eager mode the relay runs right after the transaction
        closes, so the index is updated before this method returns.
        """
        from outbox.enums import OutboxAggregateType, OutboxEventType
        from outbox.models import OutboxEvent

        write_db = self._write_db()
        with transaction.atomic(using=write_db):
            shop = self.using(write_db).create(
                owner_id=_optional_uuid(owner_id),
                name=name,
                ward_or_area=ward_or_area,
                lat=lat,
                lng=lng,
            )
            OutboxEvent.objects.using(write_db).enqueue(
                OutboxEventType.SHOP_REGISTERED,
                OutboxAggregateType.SHOP,
                shop.id,
                {"shop_id": str(shop.id)},
                dedupe_key=f"shop.registered:{shop.id}",
            )
        shop.distance_km = None  # not computed for a newly registered shop
        from outbox.relay import schedule_outbox_dispatch

        schedule_outbox_dispatch()
        return shop

    def rebuild_geo_index(self) -> int:
        """Rebuild the Redis GEO read index from active shops on the primary."""
        from services.geo import get_shop_geo_index

        shops = list(self.using(DEFAULT_DB_ALIAS).active())
        return get_shop_geo_index().rebuild(shops)


class CanonicalProductQuerySet(KambhaauQuerySet):
    def by_ids(self, ids: Iterable[str | uuid.UUID]) -> "CanonicalProductQuerySet":
        wanted = [_as_uuid(value) for value in ids]
        if not wanted:
            return self.none()
        return self.filter(id__in=wanted)

    def search_candidates(self, query: str, limit: int) -> list[Any]:
        """DB prefilter for autocomplete (meili / Postgres FTS+trigram / SQLite scan)."""
        if settings.SEARCH_BACKEND == "meilisearch":
            hits = self._meili_candidates(query, limit)
            if hits is not None:
                return hits
        if connections[DEFAULT_DB_ALIAS].vendor == "postgresql":
            return _run_on_alias(
                self.db,
                lambda alias: self._search_postgres(alias, query, limit),
            )
        return _run_on_alias(
            self.db,
            lambda alias: self._search_sqlite(alias, query, limit),
        )

    def search_ranked(self, query: str, limit: int) -> list[tuple[float, Any]]:
        """Terminal: fetch overfetched candidates and apply bilingual scoring."""
        from services.search_service import OVERFETCH_FACTOR, rank_products

        candidates = self.search_candidates(query, limit * OVERFETCH_FACTOR)
        return rank_products(query, candidates, limit)

    def _meili_candidates(self, query: str, limit: int) -> list[Any] | None:
        try:
            from services.meili import get_meili_index

            index = get_meili_index()
            if not index.is_ready():
                return None
            return index.search(query, limit)
        except Exception:
            logger.warning(
                "meilisearch lookup failed; falling back to postgres", exc_info=True
            )
            return None

    def _search_postgres(self, alias: str, query: str, limit: int) -> list[Any]:
        tsquery = prefix_tsquery(query)
        with connections[alias].cursor() as cursor:
            if tsquery:
                cursor.execute(_PREFIX_SEARCH_SQL, [tsquery, tsquery, limit])
                records = self._products_from_rows(cursor.fetchall())
                if records:
                    return records
            cursor.execute(_TRIGRAM_SEARCH_SQL, [query, query, query, query, limit])
            return self._products_from_rows(cursor.fetchall())

    def _products_from_rows(self, rows: Iterable[Any]) -> list[Any]:
        return [
            self.model(
                id=row[0],
                name_en=row[1],
                name_ne=row[2],
                brand=row[3],
                category=row[4],
                unit_value=row[5],
                unit_type=row[6],
                aliases=list(row[7] or []),
            )
            for row in rows
        ]

    def _search_sqlite(self, alias: str, query: str, limit: int) -> list[Any]:
        """SQLite/test path: evaluate the catalog and keep products scoring >= floor.

        Uses the same ``product_score`` (bilingual similarity incl. typo tolerance)
        as ranking, including JSON aliases, because SQLite has no trigram index.
        This mirrors the production trigram fallback closely enough for local
        runs and deterministic tests.
        """
        from services.search_service import SCORE_FLOOR, product_score

        matches: list[Any] = []
        for product in self.using(alias).order_by("name_en"):
            if product_score(query, product) >= SCORE_FLOOR:
                matches.append(product)
                if len(matches) >= limit:
                    break
        return matches


class ShopPriceQuerySet(KambhaauQuerySet):
    def available(self) -> "ShopPriceQuerySet":
        return self.filter(in_stock=True)

    def for_shops(self, shop_ids: Iterable[str | uuid.UUID] | None) -> "ShopPriceQuerySet":
        if shop_ids is None:
            return self
        return self.filter(shop_id__in=[_as_uuid(value) for value in shop_ids])

    def for_products(
        self, product_ids: Iterable[str | uuid.UUID] | None
    ) -> "ShopPriceQuerySet":
        if product_ids is None:
            return self
        return self.filter(product_id__in=[_as_uuid(value) for value in product_ids])

    def for_basket(
        self,
        *,
        product_ids: Iterable[str | uuid.UUID] | None,
        shop_ids: Iterable[str | uuid.UUID] | None = None,
    ) -> "ShopPriceQuerySet":
        return self.available().for_shops(shop_ids).for_products(product_ids)

    def lowest_per_product(self) -> dict[str, float]:
        """Lowest available price per product as ``{product_id: price_npr}``."""
        rows = (
            self.order_by()
            .values("product_id")
            .annotate(min_price=Min("price_npr"))
            .execute_or_fallback()
        )
        return {
            str(row["product_id"]): float(row["min_price"]) for row in rows
        }

    def bulk_upsert_with_history(self, entries: Iterable[dict[str, Any]]) -> list[str]:
        """Upsert ``shop_prices`` and append ``price_history`` in one transaction.

        Always runs on the primary (``router.db_for_write``) even when a replica
        router is active. ``in_stock`` is only set on insert, preserving the
        original upsert semantics.
        """
        from catalog.models import PriceHistory

        write_db = self._write_db()
        now = timezone.now()
        price_ids: list[str] = []
        history = []
        with transaction.atomic(using=write_db):
            for entry in entries:
                shop_id = _as_uuid(entry["shop_id"])
                product_id = _as_uuid(entry["product_id"])
                price_npr = _money_value(entry["price_npr"])
                source_type = entry["source_type"]
                submitted_by_id = _optional_uuid(entry.get("submitted_by"))
                confidence_score = _confidence_value(
                    entry.get("confidence_score", 1.0)
                )
                row, _created = self.using(write_db).update_or_create(
                    shop_id=shop_id,
                    product_id=product_id,
                    defaults={
                        "price_npr": price_npr,
                        "source_type": source_type,
                        "submitted_by_id": submitted_by_id,
                        "confidence_score": confidence_score,
                        "verified_at": now,
                    },
                )
                price_ids.append(str(row.id))
                history.append(
                    PriceHistory(
                        shop_id=shop_id,
                        product_id=product_id,
                        price_npr=price_npr,
                        source_type=source_type,
                        submitted_by_id=submitted_by_id,
                        recorded_at=now,
                    )
                )
            PriceHistory.objects.using(write_db).bulk_create(history, batch_size=500)
        return price_ids


class PriceHistoryQuerySet(KambhaauQuerySet):
    def for_shop_product(
        self, shop_id: str | uuid.UUID, product_id: str | uuid.UUID
    ) -> "PriceHistoryQuerySet":
        return self.filter(
            shop_id=_as_uuid(shop_id), product_id=_as_uuid(product_id)
        ).order_by("-recorded_at")


class IngestionJobQuerySet(KambhaauQuerySet):
    def for_user(self, user_id: str | uuid.UUID) -> "IngestionJobQuerySet":
        return self.filter(user_id=_as_uuid(user_id)).order_by("-created_at")

    def by_id(self, job_id: str | uuid.UUID) -> "IngestionJobQuerySet":
        """Filter by job UUID; malformed IDs match nothing instead of raising."""
        try:
            pk = uuid.UUID(str(job_id))
        except (ValueError, TypeError, AttributeError):
            return self.none()
        return self.filter(pk=pk)
