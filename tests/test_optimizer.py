"""Landed-cost arithmetic, freshness, routing fallback and split-stop rules."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.optimizer import (
    PUBLIC_TRANSPORT_FLAT_NPR,
    ROAD_TORTUOSITY_FACTOR,
    BasketItemRequest,
    BasketRequest,
    Point,
    candidate_radius_km,
    haversine_km,
    haversine_route_km,
    is_stale,
    money,
    optimize_basket,
    travel_cost,
)
from services.osrm_client import OSRMRouter
from tests.conftest import fallback_route_fn, fixed_route, price, product, shop

NOW = datetime(2026, 12, 19, tzinfo=timezone.utc)


def request(travel_mode: str = "motorbike", split: bool = True) -> BasketRequest:
    return BasketRequest(
        user_lat=27.67,
        user_lng=85.32,
        radius_km=3.0,
        travel_mode=travel_mode,
        allow_split_stops=split,
        items=(
            BasketItemRequest(product_id="p1", qty=2),
            BasketItemRequest(product_id="p2", qty=1),
        ),
    )


def data():
    products = [product("p1", "Rice"), product("p2", "Oil")]
    shops = [shop("s1", 27.671, 85.321), shop("s2", 27.672, 85.322)]
    prices = [
        price("s1", "p1", 100),
        price("s1", "p2", 200),
        price("s2", "p1", 120),
        price("s2", "p2", 190),
    ]
    return products, shops, prices


def product_map(products):
    return {entry.id: entry for entry in products}


@pytest.mark.parametrize(
    ("mode", "km", "expected"),
    [
        ("walking", 2.0, 0.0),
        ("motorbike", 10.0, 45.0),
        ("public_transport", 50.0, PUBLIC_TRANSPORT_FLAT_NPR),
        ("car", 10.0, 180.0),
    ],
)
def test_travel_rate_profiles(mode: str, km: float, expected: float) -> None:
    assert travel_cost(km, mode) == expected


def test_walking_candidate_cap() -> None:
    assert candidate_radius_km(3.0, "walking") == 1.5
    assert candidate_radius_km(1.0, "walking") == 1.0
    assert candidate_radius_km(3.0, "car") == 3.0


def test_haversine_known_distance_and_symmetry() -> None:
    assert haversine_km((0.0, 0.0), (0.0, 1.0)) == pytest.approx(111.195, abs=0.05)
    assert haversine_km((27.67, 85.32), (27.67, 85.32)) == 0.0
    a, b = (27.67, 85.32), (27.68, 85.33)
    assert haversine_km(a, b) == pytest.approx(haversine_km(b, a))


def test_haversine_route_applies_tortuosity_factor() -> None:
    a, b, c = (27.67, 85.32), (27.671, 85.321), (27.672, 85.325)
    expected = (haversine_km(a, b) + haversine_km(b, c)) * ROAD_TORTUOSITY_FACTOR
    assert haversine_route_km([a, b, c]) == pytest.approx(expected)
    assert haversine_route_km([a]) == 0.0
    assert ROAD_TORTUOSITY_FACTOR == 1.35


def test_staleness_window() -> None:
    assert is_stale(NOW - timedelta(days=13), NOW, 14) is False
    assert is_stale(NOW - timedelta(days=15), NOW, 14) is True
    assert is_stale(None, NOW, 14) is True
    # Naive datetimes are treated as UTC, matching the API's ISO-8601 UTC contract.
    assert is_stale(datetime(2026, 12, 1), NOW, 14) is True


def test_landed_cost_formula_and_ranking() -> None:
    products, shops, prices = data()
    result = optimize_basket(
        request(), shops, product_map(products), prices, fixed_route, now=NOW
    )
    assert result.count == 2
    first = result.results[0]
    assert first.item_subtotal == 400.0
    assert first.round_trip_km == pytest.approx(
        haversine_route_km([(27.67, 85.32), (27.671, 85.321), (27.67, 85.32)]),
        abs=0.01,
    )
    assert first.travel_cost == money(first.round_trip_km * 4.5)
    assert first.total_landed_cost_npr == money(first.item_subtotal + first.travel_cost)
    assert [option.total_landed_cost_npr for option in result.results] == sorted(
        option.total_landed_cost_npr for option in result.results
    )
    assert result.routing == "osrm"


def test_split_basket_can_beat_single_mart() -> None:
    products, shops, prices = data()
    result = optimize_basket(
        request(), shops, product_map(products), prices, fixed_route, now=NOW
    )
    assert result.best_split is not None
    assert result.best_split.savings_npr > 0
    assert len(result.best_split.stops) == 2
    assert (
        result.best_split.total_landed_cost_npr
        < result.results[0].total_landed_cost_npr
    )
    assert result.best_split.savings_npr == money(
        result.results[0].total_landed_cost_npr
        - result.best_split.total_landed_cost_npr
    )


def test_two_partial_shops_jointly_cover_basket() -> None:
    products = [product("p1", "Rice"), product("p2", "Oil")]
    shops = [shop("s1", 27.671, 85.321), shop("s2", 27.672, 85.322)]
    prices = [price("s1", "p1", 100), price("s2", "p2", 50)]

    result = optimize_basket(
        request(), shops, product_map(products), prices, fixed_route, now=NOW
    )
    assert result.count == 0  # neither shop is complete on its own
    assert len(result.partial_options) == 2
    assert result.best_split is not None
    assert result.best_split.savings_npr == 0.0  # no complete single to compare
    assert result.best_split.item_subtotal == 250.0
    covered = [
        line.product_id for stop in result.best_split.stops for line in stop.lines
    ]
    assert set(covered) == {"p1", "p2"}


def test_non_adjacent_pair_beats_adjacent_pairs() -> None:
    products = [product("p1", "Rice"), product("p2", "Oil")]
    shops = [
        shop("s1", 27.671, 85.321),
        shop("s2", 27.672, 85.322),
        shop("s3", 27.6715, 85.3215),
    ]
    prices = [
        price("s1", "p1", 100),
        price("s2", "p1", 500),
        price("s2", "p2", 500),
        price("s3", "p1", 110),
        price("s3", "p2", 40),
    ]

    result = optimize_basket(
        request(), shops, product_map(products), prices, fixed_route, now=NOW
    )
    assert result.best_split is not None
    assert {stop.shop.id for stop in result.best_split.stops} == {"s1", "s3"}
    assert result.best_split.item_subtotal == 240.0
    assert result.best_split.savings_npr > 0


def test_partial_option_includes_real_travel_and_excludes_empty_shops() -> None:
    products = [product("p1", "Rice"), product("p2", "Oil")]
    shops = [shop("s1", 27.671, 85.321), shop("s2", 27.672, 85.322)]
    prices = [price("s1", "p1", 100)]  # s2 has no requested item in stock

    result = optimize_basket(
        request(), shops, product_map(products), prices, fixed_route, now=NOW
    )
    assert [option.shop.id for option in result.partial_options] == ["s1"]
    partial = result.partial_options[0]
    route_km = haversine_route_km([(27.67, 85.32), (27.671, 85.321), (27.67, 85.32)])
    assert partial.total_landed_cost_npr == money(
        partial.item_subtotal + travel_cost(route_km, "motorbike")
    )
    assert partial.total_landed_cost_npr > partial.item_subtotal


def test_routing_fallback_is_reported_and_no_split_when_disabled() -> None:
    products, shops, prices = data()
    result = optimize_basket(
        request(split=False),
        shops,
        product_map(products),
        prices,
        fallback_route_fn,
        now=NOW,
    )
    assert result.routing == "haversine_fallback"
    assert result.best_split is None


def test_partial_options_expose_missing_items() -> None:
    products, shops, _ = data()
    only_one_price = [price("s1", "p1", 100)]
    result = optimize_basket(
        request(),
        shops,
        product_map(products),
        only_one_price,
        fixed_route,
        now=NOW,
    )
    assert result.count == 0
    assert result.partial_options
    assert result.partial_options[0].missing_count == 1
    assert result.partial_options[0].missing_items[0].product_id == "p2"


def test_walking_cap_excludes_far_shop_even_within_radius() -> None:
    rice = product("p1", "Rice")
    near = shop("s-near", 27.674, 85.32)  # ~0.44 km
    far = shop("s-far", 27.686, 85.32)  # ~1.78 km, inside 3 km radius but outside walking cap
    prices = [price("s-near", "p1", 100), price("s-far", "p1", 50)]
    basket = BasketRequest(
        user_lat=27.67,
        user_lng=85.32,
        radius_km=3.0,
        travel_mode="walking",
        allow_split_stops=False,
        items=(BasketItemRequest(product_id="p1", qty=1),),
    )
    result = optimize_basket(basket, [near, far], {"p1": rice}, prices, fixed_route, now=NOW)
    assert [option.shop.id for option in result.results] == ["s-near"]
    assert result.results[0].travel_cost == 0.0
    assert result.results[0].total_landed_cost_npr == 100.0
    assert result.partial_options == ()


def test_partial_options_capped_at_five_and_never_mixed_with_complete() -> None:
    products = [product(f"p{i}", f"Item {i}") for i in (1, 2, 3)]
    prices_map = {entry.id: entry for entry in products}
    complete = shop("s-complete", 27.671, 85.321)
    partials = [shop(f"s-partial-{i}", 27.67 + i * 0.0005, 85.32) for i in range(6)]
    prices = [
        price(complete.id, "p1", 100),
        price(complete.id, "p2", 100),
        price(complete.id, "p3", 100),
        # missing p3 (missing_count = 1)
        price(partials[0].id, "p1", 50),
        price(partials[0].id, "p2", 50),
        price(partials[1].id, "p1", 60),
        price(partials[1].id, "p2", 60),
        # missing p2 and p3 (missing_count = 2)
        price(partials[2].id, "p1", 10),
        price(partials[3].id, "p1", 20),
        price(partials[4].id, "p1", 30),
        price(partials[5].id, "p1", 40),
    ]
    basket = BasketRequest(
        user_lat=27.67,
        user_lng=85.32,
        radius_km=3.0,
        travel_mode="motorbike",
        allow_split_stops=False,
        items=tuple(
            BasketItemRequest(product_id=f"p{i}", qty=1) for i in (1, 2, 3)
        ),
    )
    result = optimize_basket(
        basket, [complete, *partials], prices_map, prices, fixed_route, now=NOW
    )
    assert [option.shop.id for option in result.results] == ["s-complete"]
    partial_shops = [option.shop.id for option in result.partial_options]
    assert len(partial_shops) == 5
    assert "s-complete" not in partial_shops
    assert partial_shops == [
        "s-partial-0",
        "s-partial-1",
        "s-partial-2",
        "s-partial-3",
        "s-partial-4",
    ]  # s-partial-5 (the most expensive partial) is dropped by the cap
    assert [option.missing_count for option in result.partial_options] == [
        1,
        1,
        2,
        2,
        2,
    ]
    assert [option.item_subtotal for option in result.partial_options] == [
        100.0,
        120.0,
        10.0,
        20.0,
        30.0,
    ]
    full_ids = {option.shop.id for option in result.results}
    assert full_ids.isdisjoint(partial_shops)


def test_public_transport_flat_fare_and_car_rate_in_optimizer() -> None:
    products, shops, prices = data()
    transit = optimize_basket(
        request(travel_mode="public_transport", split=False),
        shops,
        product_map(products),
        prices,
        fixed_route,
        now=NOW,
    )
    assert transit.results
    for option in transit.results:
        assert option.travel_cost == PUBLIC_TRANSPORT_FLAT_NPR
        assert option.total_landed_cost_npr == money(
            option.item_subtotal + PUBLIC_TRANSPORT_FLAT_NPR
        )

    car = optimize_basket(
        request(travel_mode="car", split=False),
        shops,
        product_map(products),
        prices,
        fixed_route,
        now=NOW,
    )
    assert car.results
    for option in car.results:
        route_km = haversine_route_km(
            [(27.67, 85.32), (option.shop.lat, option.shop.lng), (27.67, 85.32)]
        )
        assert option.travel_cost == money(route_km * 18.0)
        assert option.total_landed_cost_npr == money(
            option.item_subtotal + option.travel_cost
        )


def test_stale_flag_on_lines_older_than_staleness_window() -> None:
    products = [product("p1", "Rice"), product("p2", "Oil")]
    shops = [shop("s1", 27.671, 85.321)]
    prices = [
        price("s1", "p1", 100, verified_at=NOW - timedelta(days=13)),
        price("s1", "p2", 200, verified_at=NOW - timedelta(days=15)),
    ]
    basket = BasketRequest(
        user_lat=27.67,
        user_lng=85.32,
        radius_km=3.0,
        travel_mode="motorbike",
        allow_split_stops=False,
        items=(
            BasketItemRequest(product_id="p1", qty=1),
            BasketItemRequest(product_id="p2", qty=1),
        ),
    )
    result = optimize_basket(
        basket,
        shops,
        product_map(products),
        prices,
        fixed_route,
        now=NOW,
        staleness_days=14,
    )
    lines = {line.product_id: line for line in result.results[0].lines}
    assert lines["p1"].is_stale is False
    assert lines["p2"].is_stale is True

    stricter = optimize_basket(
        basket,
        shops,
        product_map(products),
        prices,
        fixed_route,
        now=NOW,
        staleness_days=7,
    )
    assert all(line.is_stale for line in stricter.results[0].lines)


def test_split_routing_is_pruned_once_subtotal_cannot_beat_best_total() -> None:
    products = [product("p1", "Rice"), product("p2", "Oil")]
    # s1+s2 form a cheap split (subtotal 100); s3+s4 form a valid but expensive
    # split (subtotal 160). Complete single-mart options exist for all four.
    shops = [
        shop("s1", 27.671, 85.321),
        shop("s2", 27.672, 85.322),
        shop("s3", 27.673, 85.323),
        shop("s4", 27.674, 85.324),
    ]
    prices = [
        price("s1", "p1", 50),
        price("s1", "p2", 60),
        price("s2", "p1", 60),
        price("s2", "p2", 50),
        price("s3", "p1", 80),
        price("s3", "p2", 95),
        price("s4", "p1", 95),
        price("s4", "p2", 80),
    ]
    basket = BasketRequest(
        user_lat=27.67,
        user_lng=85.32,
        radius_km=3.0,
        travel_mode="motorbike",
        allow_split_stops=True,
        items=(
            BasketItemRequest(product_id="p1", qty=1),
            BasketItemRequest(product_id="p2", qty=1),
        ),
    )
    routed_waypoints: list[list[Point]] = []

    def counting_route(waypoints):
        routed_waypoints.append(list(waypoints))
        return fixed_route(waypoints)

    result = optimize_basket(
        basket, shops, product_map(products), prices, counting_route, now=NOW
    )

    assert result.best_split is not None
    assert {stop.shop.id for stop in result.best_split.stops} == {"s1", "s2"}
    assert result.best_split.item_subtotal == 100.0
    # 4 complete single-shop routes + only the cheapest split candidate routed;
    # the 160-subtotal pair is skipped without a route lookup.
    assert len(routed_waypoints) == 5
    assert sum(1 for waypoints in routed_waypoints if len(waypoints) == 4) == 1


def test_osrm_client_reuses_one_http_client() -> None:
    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"routes": [{"distance": 1200.0}]}

    class FakeClient:
        def __init__(self) -> None:
            self.urls: list[str] = []
            self.closed = False

        def get(self, url: str, params: dict | None = None) -> FakeResponse:
            self.urls.append(url)
            return FakeResponse()

        def close(self) -> None:
            self.closed = True

    fake_client = FakeClient()
    router = OSRMRouter("http://osrm.test", 1.0, client=fake_client)  # type: ignore[arg-type]
    first = router.route([(27.67, 85.32), (27.671, 85.321)])
    second = router.route([(27.67, 85.32), (27.672, 85.322)])

    assert first.source == "osrm" and first.km == 1.2
    assert second.source == "osrm"
    assert len(fake_client.urls) == 2
    assert fake_client.urls[0].startswith("http://osrm.test/route/v1/driving/")
    router.close()
    assert fake_client.closed is True


def test_osrm_client_falls_back_without_network() -> None:
    with OSRMRouter("http://127.0.0.1:9", timeout=0.01) as router:
        result = router.route([(27.67, 85.32), (27.671, 85.321), (27.67, 85.32)])
    assert result.source == "haversine_fallback"
    assert result.km == pytest.approx(
        haversine_route_km([(27.67, 85.32), (27.671, 85.321), (27.67, 85.32)])
    )
