"""Custom QuerySet/Manager behaviour on the SQLite test DB + router fallback."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.db import connections
from django.db.utils import OperationalError

from catalog.ids import new_uuid
from catalog.managers import CanonicalProductQuerySet, KambhaauQuerySet
from catalog.models import (
    CanonicalProduct,
    IngestionJob,
    PriceHistory,
    Shop,
    ShopPrice,
    User,
)
from services.search_service import OVERFETCH_FACTOR
from tests.conftest import make_price, make_product, make_shop, make_user, product

pytestmark = pytest.mark.django_db


@contextmanager
def _configured_replica(settings, replica_config: dict):
    """Temporarily expose a ``replica`` alias to both settings and Django's handler."""
    original_connection_settings = connections.settings
    databases = connections.configure_settings(
        {**dict(settings.DATABASES), "replica": replica_config}
    )
    settings.DATABASES = databases
    connections.settings = databases
    try:
        yield
    finally:
        try:
            connections["replica"].close()
        except Exception:
            pass
        try:
            delattr(connections._connections, "replica")
        except AttributeError:
            pass
        connections.settings = original_connection_settings


# --- UserQuerySet ------------------------------------------------------------
def test_user_queryset_roles_and_trust_bump() -> None:
    merchant = make_user("9800000001", role="merchant")
    shopper = make_user("9800000002", role="shopper")

    assert list(User.objects.merchants()) == [merchant]
    assert list(User.objects.shoppers()) == [shopper]

    assert User.objects.bump_trust(shopper.id) == 1
    assert User.objects.bump_trust(shopper.id) == 1
    shopper.refresh_from_db()
    assert shopper.trust_score == 12
    merchant.refresh_from_db()
    assert merchant.trust_score == 10


# --- ShopQuerySet ------------------------------------------------------------
def test_shop_queryset_active_and_verified_chaining() -> None:
    make_shop("A")
    make_shop("B", is_verified_merchant=False)
    make_shop("C", is_active=False)

    assert {shop.name for shop in Shop.objects.active()} == {"A", "B"}
    assert [shop.name for shop in Shop.objects.active().verified()] == ["A"]
    assert {shop.name for shop in Shop.objects.verified()} == {"A", "C"}


def test_shop_nearby_orders_by_distance_and_annotates_distance() -> None:
    make_shop("Far", 27.75, 85.40)  # ~9.6 km
    make_shop("Middle", 27.68, 85.33)  # ~1.5 km
    near = make_shop("Near", 27.671, 85.321)  # ~0.16 km
    make_shop("Inactive", 27.671, 85.321, is_active=False)

    shops = Shop.objects.active().nearby(27.67, 85.32, 3.0)

    assert [shop.name for shop in shops] == ["Near", "Middle"]
    assert shops[0].id == near.id
    assert isinstance(shops[0].id, type(near.id))
    assert shops[0].distance_km < shops[1].distance_km
    assert shops[0].distance_km == pytest.approx(0.16, abs=0.05)

    tight = Shop.objects.active().nearby(27.67, 85.32, 0.5)
    assert [shop.name for shop in tight] == ["Near"]


def test_shop_register_creates_shop_on_primary() -> None:
    owner = make_user("9800000010", role="merchant")
    shop = Shop.objects.register(
        name="New Kirana",
        ward_or_area="Lagankhel",
        lat=27.678,
        lng=85.324,
        owner_id=str(owner.id),
    )
    assert shop.distance_km is None
    row = Shop.objects.get(id=shop.id)
    assert row.name == "New Kirana"
    assert row.ward_or_area == "Lagankhel"
    assert row.owner_id == owner.id
    assert row.is_active is True
    assert row.is_verified_merchant is False


def test_shop_register_writes_through_to_redis_and_tolerates_failure(
    settings, monkeypatch
) -> None:
    settings.GEO_BACKEND = "redis"
    added: list[tuple] = []

    class FakeGeo:
        def add_shop(self, *args) -> None:
            added.append(args)

    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: FakeGeo())
    shop = Shop.objects.register(
        name="Geo Shop", ward_or_area="Jawalakhel", lat=27.67, lng=85.32
    )
    assert added == [
        (str(shop.id), "Geo Shop", "Jawalakhel", 27.67, 85.32, False)
    ]

    class BrokenGeo:
        def add_shop(self, *args) -> None:
            raise RuntimeError("redis down")

    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: BrokenGeo())
    still = Shop.objects.register(
        name="Still Works", ward_or_area=None, lat=27.671, lng=85.321
    )
    assert Shop.objects.filter(id=still.id).exists()


def test_shop_nearby_uses_redis_hits_and_falls_back_on_error(
    settings, monkeypatch
) -> None:
    settings.GEO_BACKEND = "redis"
    make_shop("Primary Shop", 27.671, 85.321)
    hit_id = str(new_uuid())
    hit = SimpleNamespace(
        id=hit_id,
        name="Redis Shop",
        ward_or_area="Redis Area",
        lat=27.671,
        lng=85.321,
        is_verified_merchant=True,
        distance_km=0.42,
    )

    class FakeGeo:
        def nearby(self, lat, lng, radius_km):
            return [hit]

    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: FakeGeo())
    shops = Shop.objects.active().nearby(27.67, 85.32, 3.0)
    assert [(str(shop.id), shop.name, shop.distance_km) for shop in shops] == [
        (hit_id, "Redis Shop", 0.42)
    ]

    class BrokenGeo:
        def nearby(self, lat, lng, radius_km):
            raise RuntimeError("redis down")

    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: BrokenGeo())
    fallback = Shop.objects.active().nearby(27.67, 85.32, 3.0)
    assert [shop.name for shop in fallback] == ["Primary Shop"]


def test_shop_rebuild_geo_index_hands_active_shops_to_index(monkeypatch) -> None:
    make_shop("A")
    make_shop("B")
    make_shop("Hidden", is_active=False)
    received: list[str] = []

    class FakeGeo:
        def rebuild(self, shops):
            received.extend(shop.name for shop in shops)
            return len(shops)

    monkeypatch.setattr("services.geo.get_shop_geo_index", lambda: FakeGeo())
    assert Shop.objects.rebuild_geo_index() == 2
    assert set(received) == {"A", "B"}


# --- CanonicalProductQuerySet ------------------------------------------------
def test_product_by_ids_and_empty_ids() -> None:
    rice = make_product("Rice", name_ne=None, aliases=[])
    oil = make_product("Oil", name_ne=None, aliases=[])

    assert [p.id for p in CanonicalProduct.objects.by_ids([str(rice.id)])] == [rice.id]
    assert {p.id for p in CanonicalProduct.objects.by_ids([rice.id, oil.id])} == {
        rice.id,
        oil.id,
    }
    assert list(CanonicalProduct.objects.by_ids([])) == []


def test_product_search_candidates_matches_names_and_aliases() -> None:
    rice = make_product(
        aliases=("jeera masino", "chaamal", "chamal", "चामल"),
        name_ne="जीरा मसिनो चामल",
    )

    for query in ("chaamal", "Chamal", "चामल", "जीरा"):
        assert [
            p.id for p in CanonicalProduct.objects.search_candidates(query, 10)
        ] == [rice.id], query
    assert CanonicalProduct.objects.search_candidates("zzzzzz", 10) == []


def test_product_search_candidates_typo_tolerance_without_exact_alias() -> None:
    # Only alias is "chaamal"; query "chamal" is one letter off and must still match.
    rice = make_product(
        "Jeera Masino Rice", name_ne=None, aliases=["chaamal"]
    )
    ids = [p.id for p in CanonicalProduct.objects.search_candidates("chamal", 10)]
    assert ids == [rice.id]


def test_product_search_candidates_respects_limit_and_name_order() -> None:
    make_product("Rice A", name_ne=None, aliases=[])
    make_product("Rice B", name_ne=None, aliases=[])
    make_product("Rice C", name_ne=None, aliases=[])
    limited = CanonicalProduct.objects.search_candidates("rice", 2)
    assert [p.name_en for p in limited] == ["Rice A", "Rice B"]


def test_product_search_ranked_overfetches_and_ranks(monkeypatch) -> None:
    make_product("Chamal", name_ne=None, aliases=[])
    make_product("Chamal Rice", name_ne=None, aliases=[])
    captured: dict[str, int] = {}
    original = CanonicalProductQuerySet.search_candidates

    def spy(self, query: str, limit: int):
        captured["limit"] = limit
        return original(self, query, limit)

    monkeypatch.setattr(CanonicalProductQuerySet, "search_candidates", spy)
    ranked = CanonicalProduct.objects.search_ranked("chamal", 1)

    assert captured["limit"] == 1 * OVERFETCH_FACTOR
    assert len(ranked) == 1
    assert ranked[0][0] == 1.0
    assert ranked[0][1].name_en == "Chamal"


def test_product_search_uses_meili_when_ready_and_falls_back(settings, monkeypatch) -> None:
    settings.SEARCH_BACKEND = "meilisearch"
    make_product()
    meili_product = product(str(new_uuid()), "Meili Rice")
    seen: list[tuple[str, int]] = []

    class ReadyIndex:
        def is_ready(self) -> bool:
            return True

        def search(self, query: str, limit: int):
            seen.append((query, limit))
            return [meili_product]

    monkeypatch.setattr("services.meili.get_meili_index", lambda: ReadyIndex())
    assert CanonicalProduct.objects.search_candidates("anything", 5) == [meili_product]
    assert seen == [("anything", 5)]

    class NotReadyIndex:
        def is_ready(self) -> bool:
            return False

    monkeypatch.setattr("services.meili.get_meili_index", lambda: NotReadyIndex())
    fallback = CanonicalProduct.objects.search_candidates("chaamal", 5)
    assert [p.name_en for p in fallback] == ["Jeera Masino Rice"]

    def broken_index():
        raise RuntimeError("meili down")

    monkeypatch.setattr("services.meili.get_meili_index", broken_index)
    fallback_again = CanonicalProduct.objects.search_candidates("chaamal", 5)
    assert [p.name_en for p in fallback_again] == ["Jeera Masino Rice"]


# --- ShopPriceQuerySet / PriceHistoryQuerySet --------------------------------
def test_price_queryset_available_filters_and_chaining() -> None:
    shop_a = make_shop("A")
    shop_b = make_shop("B", 27.672, 85.322)
    rice = make_product("Rice", name_ne=None, aliases=[])
    oil = make_product("Oil", name_ne=None, aliases=[])
    p1 = make_price(shop_a, rice, 100.0)
    p2 = make_price(shop_a, oil, 200.0)
    p3 = make_price(shop_b, rice, 120.0)
    paused = make_price(shop_b, oil, 50.0, in_stock=False)

    assert {p.id for p in ShopPrice.objects.available()} == {p1.id, p2.id, p3.id}
    assert paused.id not in {p.id for p in ShopPrice.objects.available()}
    assert [p.id for p in ShopPrice.objects.available().for_shops([shop_b.id])] == [
        p3.id
    ]
    assert {p.id for p in ShopPrice.objects.available().for_products([rice.id])} == {
        p1.id,
        p3.id,
    }
    basket = ShopPrice.objects.for_basket(
        product_ids=[rice.id, oil.id], shop_ids=[shop_a.id]
    )
    assert {p.id for p in basket} == {p1.id, p2.id}
    assert ShopPrice.objects.for_shops([]).count() == 0


def test_price_lowest_per_product_ignores_out_of_stock() -> None:
    shop_a = make_shop("A")
    shop_b = make_shop("B", 27.672, 85.322)
    shop_c = make_shop("C", 27.673, 85.323)
    rice = make_product("Rice", name_ne=None, aliases=[])
    oil = make_product("Oil", name_ne=None, aliases=[])
    make_price(shop_a, rice, 120.0)
    make_price(shop_b, rice, 95.0)
    make_price(shop_c, rice, 10.0, in_stock=False)
    make_price(shop_a, oil, 250.0)

    assert ShopPrice.objects.available().for_products([rice.id]).lowest_per_product() == {
        str(rice.id): 95.0
    }
    assert ShopPrice.objects.available().lowest_per_product() == {
        str(rice.id): 95.0,
        str(oil.id): 250.0,
    }


def test_bulk_upsert_creates_then_updates_and_appends_history() -> None:
    shop = make_shop("A")
    product_row = make_product("Rice", name_ne=None, aliases=[])

    first_ids = ShopPrice.objects.bulk_upsert_with_history(
        [
            {
                "shop_id": str(shop.id),
                "product_id": str(product_row.id),
                "price_npr": 100.0,
                "source_type": "merchant_manual",
            }
        ]
    )
    assert len(first_ids) == 1
    row = ShopPrice.objects.get()
    assert str(row.id) == first_ids[0]
    assert row.price_npr == Decimal("100.00")
    assert row.confidence_score == Decimal("1.00")
    assert row.in_stock is True
    first_verified = row.verified_at

    second_ids = ShopPrice.objects.bulk_upsert_with_history(
        [
            {
                "shop_id": str(shop.id),
                "product_id": str(product_row.id),
                "price_npr": 120.456,
                "source_type": "crowd_manual",
                "confidence_score": 0.456,
            }
        ]
    )
    assert second_ids == first_ids
    assert ShopPrice.objects.count() == 1
    row.refresh_from_db()
    assert row.price_npr == Decimal("120.46")
    assert row.confidence_score == Decimal("0.46")
    assert row.source_type == "crowd_manual"
    assert row.verified_at >= first_verified

    history = PriceHistory.objects.filter(shop=shop, product=product_row)
    assert history.count() == 2
    assert {entry.price_npr for entry in history} == {
        Decimal("100.00"),
        Decimal("120.46"),
    }

    # Upstream upsert semantics: in_stock is only set on insert, not on update.
    ShopPrice.objects.filter(id=row.id).update(in_stock=False)
    ShopPrice.objects.bulk_upsert_with_history(
        [
            {
                "shop_id": str(shop.id),
                "product_id": str(product_row.id),
                "price_npr": 130.0,
                "source_type": "merchant_manual",
            }
        ]
    )
    row.refresh_from_db()
    assert row.price_npr == Decimal("130.00")
    assert row.in_stock is False


def test_bulk_upsert_with_history_is_atomic() -> None:
    shop = make_shop("A")
    product_row = make_product("Rice", name_ne=None, aliases=[])
    entries = [
        {
            "shop_id": str(shop.id),
            "product_id": str(product_row.id),
            "price_npr": 100.0,
            "source_type": "merchant_manual",
        },
        {
            "shop_id": "not-a-uuid",  # fails validation after the first write
            "product_id": str(product_row.id),
            "price_npr": 50.0,
            "source_type": "merchant_manual",
        },
    ]
    with pytest.raises(ValueError):
        ShopPrice.objects.bulk_upsert_with_history(entries)
    assert ShopPrice.objects.count() == 0
    assert PriceHistory.objects.count() == 0


def test_write_helpers_ignore_a_chained_replica_alias() -> None:
    shop = make_shop("A")
    product_row = make_product("Rice", name_ne=None, aliases=[])
    user = make_user("9800000077")

    ids = ShopPrice.objects.using("replica").bulk_upsert_with_history(
        [
            {
                "shop_id": str(shop.id),
                "product_id": str(product_row.id),
                "price_npr": 88.0,
                "source_type": "merchant_manual",
            }
        ]
    )
    assert len(ids) == 1
    assert ShopPrice.objects.filter(id=ids[0]).exists()
    assert PriceHistory.objects.count() == 1

    assert User.objects.using("replica").bump_trust(user.id) == 1
    user.refresh_from_db()
    assert user.trust_score == 11

    created = Shop.objects.using("replica").register(
        name="Direct Write", ward_or_area=None, lat=27.671, lng=85.321
    )
    assert Shop.objects.using("default").filter(id=created.id).exists()


def test_price_history_for_shop_product_orders_newest_first() -> None:
    shop = make_shop("A")
    rice = make_product("Rice", name_ne=None, aliases=[])
    oil = make_product("Oil", name_ne=None, aliases=[])
    older = PriceHistory.objects.create(
        shop=shop,
        product=rice,
        price_npr=Decimal("90.00"),
        source_type="merchant_manual",
        recorded_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
    )
    newer = PriceHistory.objects.create(
        shop=shop,
        product=rice,
        price_npr=Decimal("95.00"),
        source_type="merchant_manual",
        recorded_at=datetime(2026, 12, 2, tzinfo=timezone.utc),
    )
    PriceHistory.objects.create(
        shop=shop,
        product=oil,
        price_npr=Decimal("200.00"),
        source_type="merchant_manual",
        recorded_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
    )

    rows = list(PriceHistory.objects.for_shop_product(shop.id, rice.id))
    assert [row.id for row in rows] == [newer.id, older.id]


# --- IngestionJobQuerySet ----------------------------------------------------
def test_ingestion_job_for_user_orders_newest_first() -> None:
    user = make_user("9800000050")
    other = make_user("9800000051")
    older = IngestionJob.objects.create(user=user, input_type="voice", status="pending")
    newer = IngestionJob.objects.create(user=user, input_type="voice", status="pending")
    IngestionJob.objects.create(user=other, input_type="voice", status="pending")
    IngestionJob.objects.filter(id=older.id).update(
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)
    )
    IngestionJob.objects.filter(id=newer.id).update(
        created_at=datetime(2026, 12, 2, tzinfo=timezone.utc)
    )

    assert [job.id for job in IngestionJob.objects.for_user(user.id)] == [
        newer.id,
        older.id,
    ]


# --- Replica evaluation fallback --------------------------------------------
def test_execute_or_fallback_retries_primary_on_connection_error(caplog) -> None:
    class StubQuerySet:
        db = "replica"

        def using(self, alias: str):
            if alias == "default":
                return ["from-primary"]
            return self

        def __iter__(self):
            raise OperationalError("replica down")

    with caplog.at_level("WARNING", logger="catalog.managers"):
        result = KambhaauQuerySet.execute_or_fallback(StubQuerySet())

    assert result == ["from-primary"]
    assert "retrying on primary" in caplog.text


def test_execute_or_fallback_does_not_retry_when_alias_is_primary() -> None:
    class PrimaryStub:
        db = "default"

        def __iter__(self):
            yield "primary-row"

        def using(self, alias: str):
            raise AssertionError("primary failures must not self-retry")

    assert KambhaauQuerySet.execute_or_fallback(PrimaryStub()) == ["primary-row"]

    class FailingPrimaryStub:
        db = "default"

        def __iter__(self):
            raise OperationalError("primary down")

        def using(self, alias: str):
            raise AssertionError("primary failures must not self-retry")

    with pytest.raises(OperationalError):
        KambhaauQuerySet.execute_or_fallback(FailingPrimaryStub())


def test_execute_or_fallback_propagates_non_connection_errors() -> None:
    class BrokenStub:
        db = "replica"

        def using(self, alias: str):
            return []

        def __iter__(self):
            raise ValueError("a bug, not a dead replica")

    with pytest.raises(ValueError, match="a bug"):
        KambhaauQuerySet.execute_or_fallback(BrokenStub())


def test_queryset_reads_fall_back_to_primary_when_router_replica_is_broken(
    settings, tmp_path, caplog, django_db_blocker
) -> None:
    make_shop("Primary Shop", 27.671, 85.321)
    settings.DATABASE_ROUTERS = ["config.routers.PrimaryReplicaRouter"]
    replica_config = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(tmp_path / "missing-dir" / "replica.sqlite3"),
    }
    with django_db_blocker.unblock(), _configured_replica(settings, replica_config):
        with caplog.at_level("WARNING", logger="catalog.managers"):
            shops = Shop.objects.active().execute_or_fallback()
            nearby = Shop.objects.active().nearby(27.67, 85.32, 3.0)
        assert [shop.name for shop in shops] == ["Primary Shop"]
        assert [shop.name for shop in nearby] == ["Primary Shop"]
        assert "retrying on primary" in caplog.text

        # Writes resolve the write alias through the router and never touch replica.
        written = Shop.objects.register(
            name="Written", ward_or_area=None, lat=27.672, lng=85.322
        )
        assert Shop.objects.using("default").filter(id=written.id).exists()
