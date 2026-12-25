"""Pure landed-cost math and basket optimization; no external I/O, sync only.

Routing is injected as a plain callable, so every rule is testable without OSRM,
PostgreSQL, or a clock. Inputs are duck-typed evaluated model instances (Shop,
CanonicalProduct, ShopPrice); response shapes are frozen dataclasses that DRF
serializers read via attributes.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import combinations
from typing import Any, Literal

Point = tuple[float, float]
RoutingSource = Literal["osrm", "haversine_fallback"]
RoutingFn = Callable[[Sequence[Point]], "RouteResult"]
ROAD_TORTUOSITY_FACTOR = 1.35

# Locked cost model (NPR), mirrored from the original app/config.py constants.
TRAVEL_RATES_NPR_PER_KM: dict[str, float] = {
    "walking": 0.0,
    "motorbike": 4.5,
    "public_transport": 0.0,
    "car": 18.0,
}
PUBLIC_TRANSPORT_FLAT_NPR = 20.0
WALKING_CANDIDATE_CAP_KM = 1.5


# --- Request (plain input records) -----------------------------------------
@dataclass(frozen=True)
class BasketItemRequest:
    product_id: str
    qty: float


@dataclass(frozen=True)
class BasketRequest:
    user_lat: float
    user_lng: float
    radius_km: float
    travel_mode: str
    allow_split_stops: bool
    items: Sequence[BasketItemRequest]


# --- Response records -------------------------------------------------------
@dataclass(frozen=True)
class RouteResult:
    km: float
    source: RoutingSource


@dataclass(frozen=True)
class ShopCard:
    id: str
    name: str
    ward_or_area: str | None
    lat: float
    lng: float
    is_verified_merchant: bool = False


@dataclass(frozen=True)
class BasketLine:
    product_id: str
    name_en: str
    name_ne: str | None
    qty: float
    unit_price: float
    line_total: float
    is_stale: bool = False


@dataclass(frozen=True)
class BasketOption:
    shop: ShopCard
    lines: tuple[BasketLine, ...]
    item_subtotal: float
    round_trip_km: float
    travel_cost: float
    total_landed_cost_npr: float


@dataclass(frozen=True)
class MissingItem:
    product_id: str
    name_en: str
    name_ne: str | None = None


@dataclass(frozen=True)
class PartialOption:
    shop: ShopCard
    lines: tuple[BasketLine, ...]
    missing_items: tuple[MissingItem, ...]
    missing_count: int
    item_subtotal: float
    total_landed_cost_npr: float


@dataclass(frozen=True)
class SplitStop:
    shop: ShopCard
    lines: tuple[BasketLine, ...]
    item_subtotal: float


@dataclass(frozen=True)
class BestSplit:
    stops: tuple[SplitStop, ...]
    item_subtotal: float
    total_km: float
    travel_cost: float
    total_landed_cost_npr: float
    savings_npr: float


@dataclass(frozen=True)
class BasketOptimizeResponse:
    results: tuple[BasketOption, ...]
    partial_options: tuple[PartialOption, ...]
    best_split: BestSplit | None
    routing: str = "haversine_fallback"
    count: int = 0


@dataclass(frozen=True)
class _ShopLineSet:
    shop: Any
    lines: list[BasketLine]
    missing: list[MissingItem]
    subtotal: float


# --- Pure math --------------------------------------------------------------
def money(value: float) -> float:
    """NPR amounts are rounded to paisa (two decimals)."""
    return float(round(value, 2))


def haversine_km(a: Point, b: Point) -> float:
    """Great-circle distance between two (lat, lng) points."""
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    )
    return 6371.0088 * 2 * math.asin(math.sqrt(min(1.0, h)))


def haversine_route_km(waypoints: Sequence[Point]) -> float:
    """Route length with the Haversine × 1.35 road-tortuosity fallback."""
    if len(waypoints) < 2:
        return 0.0
    legs = (haversine_km(a, b) for a, b in zip(waypoints, waypoints[1:]))
    return sum(legs) * ROAD_TORTUOSITY_FACTOR


def fallback_route(waypoints: Sequence[Point]) -> RouteResult:
    return RouteResult(km=haversine_route_km(waypoints), source="haversine_fallback")


def travel_cost(
    round_trip_km: float,
    travel_mode: str,
    rates: Mapping[str, float] | None = None,
    flat_transport_fare: float = PUBLIC_TRANSPORT_FLAT_NPR,
) -> float:
    """Round-trip travel cost in NPR for the chosen travel profile."""
    if travel_mode == "public_transport":
        return money(flat_transport_fare)
    rate = (rates or TRAVEL_RATES_NPR_PER_KM)[travel_mode]
    return money(round_trip_km * rate)


def candidate_radius_km(radius_km: float, travel_mode: str) -> float:
    """Walking candidates are capped at 1.5 km one-way."""
    if travel_mode == "walking":
        return min(radius_km, WALKING_CANDIDATE_CAP_KM)
    return radius_km


def is_stale(verified_at: datetime | None, now: datetime, staleness_days: int) -> bool:
    """Prices older than the freshness window show an Estimated badge."""
    if verified_at is None:
        return True
    checked = (
        verified_at.replace(tzinfo=timezone.utc)
        if verified_at.tzinfo is None
        else verified_at
    )
    current = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now
    return checked < current - timedelta(days=staleness_days)


# --- Internals --------------------------------------------------------------
def _shop_card(shop: Any) -> ShopCard:
    return ShopCard(
        id=str(shop.id),
        name=shop.name,
        ward_or_area=shop.ward_or_area,
        lat=shop.lat,
        lng=shop.lng,
        is_verified_merchant=shop.is_verified_merchant,
    )


def _missing_item(product: Any | None, product_id: str) -> MissingItem:
    return MissingItem(
        product_id=str(product_id),
        name_en=product.name_en if product else str(product_id),
        name_ne=product.name_ne if product else None,
    )


def _line(
    product_id: str,
    product: Any | None,
    qty: float,
    unit_price: float,
    now: datetime,
    staleness_days: int,
    verified_at: datetime | None,
) -> BasketLine:
    return BasketLine(
        product_id=str(product_id),
        name_en=product.name_en if product else str(product_id),
        name_ne=product.name_ne if product else None,
        qty=qty,
        unit_price=money(unit_price),
        line_total=money(unit_price * qty),
        is_stale=is_stale(verified_at, now, staleness_days),
    )


def _route_many(
    route: RoutingFn, waypoints: Sequence[Sequence[Point]]
) -> list[RouteResult]:
    return [route(points) for points in waypoints]


def optimize_basket(
    request: BasketRequest,
    shops: Sequence[Any],
    products: Mapping[str, Any],
    prices: Iterable[Any],
    route: RoutingFn,
    *,
    now: datetime | None = None,
    staleness_days: int = 14,
) -> BasketOptimizeResponse:
    """Rank complete single-mart options and optionally find a cheaper 2-stop split."""
    current = now or datetime.now(timezone.utc)
    origin: Point = (request.user_lat, request.user_lng)
    radius = candidate_radius_km(request.radius_km, request.travel_mode)
    eligible = [
        shop for shop in shops if haversine_km(origin, (shop.lat, shop.lng)) <= radius
    ]
    by_shop: dict[str, dict[str, Any]] = {}
    for price in prices:
        if price.in_stock:
            by_shop.setdefault(str(price.shop_id), {})[str(price.product_id)] = price

    complete_rows: list[tuple[Any, list[BasketLine], float]] = []
    partials: list[_ShopLineSet] = []
    routing: set[RoutingSource] = set()

    for shop in eligible:
        available = by_shop.get(str(shop.id), {})
        lines: list[BasketLine] = []
        missing: list[MissingItem] = []
        subtotal = 0.0
        for item in request.items:
            price = available.get(str(item.product_id))
            product = products.get(str(item.product_id))
            if price is None:
                missing.append(_missing_item(product, item.product_id))
                continue
            line = _line(
                item.product_id,
                product,
                item.qty,
                float(price.price_npr),
                current,
                staleness_days,
                price.verified_at,
            )
            lines.append(line)
            subtotal += line.line_total
        if not lines:
            continue  # a shop with no requested item in stock is not an option
        subtotal = money(subtotal)
        if missing:
            partials.append(
                _ShopLineSet(shop=shop, lines=lines, missing=missing, subtotal=subtotal)
            )
        else:
            complete_rows.append((shop, lines, subtotal))

    options: list[BasketOption] = []
    complete_routes = _route_many(
        route, [[origin, (shop.lat, shop.lng), origin] for shop, _, _ in complete_rows]
    )
    for (shop, lines, subtotal), result in zip(complete_rows, complete_routes):
        routing.add(result.source)
        travel = travel_cost(result.km, request.travel_mode)
        options.append(
            BasketOption(
                shop=_shop_card(shop),
                lines=tuple(lines),
                item_subtotal=subtotal,
                round_trip_km=money(result.km),
                travel_cost=travel,
                total_landed_cost_npr=money(subtotal + travel),
            )
        )
    options.sort(key=lambda option: (option.total_landed_cost_npr, option.shop.id))
    partials.sort(
        key=lambda candidate: (
            len(candidate.missing),
            candidate.subtotal,
            str(candidate.shop.id),
        )
    )
    del partials[5:]
    partial_options: list[PartialOption] = []
    partial_routes = _route_many(
        route,
        [[origin, (c.shop.lat, c.shop.lng), origin] for c in partials],
    )
    for candidate, result in zip(partials, partial_routes):
        routing.add(result.source)
        travel = travel_cost(result.km, request.travel_mode)
        partial_options.append(
            PartialOption(
                shop=_shop_card(candidate.shop),
                lines=tuple(candidate.lines),
                missing_items=tuple(candidate.missing),
                missing_count=len(candidate.missing),
                item_subtotal=candidate.subtotal,
                total_landed_cost_npr=money(candidate.subtotal + travel),
            )
        )

    best_split: BestSplit | None = None
    if request.allow_split_stops:
        best_total: float | None = None
        best_candidate: (
            tuple[Any, Any, list[BasketLine], list[BasketLine], float, float]
            | None
        ) = None
        # Adjacent complete shops are not necessarily the cheapest pair: two
        # shops that each cover only part of the basket may be the best cover.
        split_candidates: list[
            tuple[
                Any,
                Any,
                list[BasketLine],
                list[BasketLine],
                float,
                list[Point],
            ]
        ] = []
        for shop_a, shop_b in combinations(eligible, 2):
            prices_a = by_shop.get(str(shop_a.id), {})
            prices_b = by_shop.get(str(shop_b.id), {})
            lines_a: list[BasketLine] = []
            lines_b: list[BasketLine] = []
            subtotal_a = subtotal_b = 0.0
            covers_all = True
            for item in request.items:
                price_a = prices_a.get(str(item.product_id))
                price_b = prices_b.get(str(item.product_id))
                if price_a is None and price_b is None:
                    covers_all = False
                    break
                to_a = price_a is not None and (
                    price_b is None
                    or float(price_a.price_npr) <= float(price_b.price_npr)
                )
                chosen_price = price_a if to_a else price_b
                assert chosen_price is not None  # covers_all guarantees one price
                target = lines_a if to_a else lines_b
                product = products.get(str(item.product_id))
                line = _line(
                    item.product_id,
                    product,
                    item.qty,
                    float(chosen_price.price_npr),
                    current,
                    staleness_days,
                    chosen_price.verified_at,
                )
                target.append(line)
                if to_a:
                    subtotal_a += line.line_total
                else:
                    subtotal_b += line.line_total
            if not covers_all or not lines_a or not lines_b:
                continue  # not a real two-stop cover of the whole basket
            split_candidates.append(
                (
                    shop_a,
                    shop_b,
                    lines_a,
                    lines_b,
                    money(subtotal_a + subtotal_b),
                    [origin, (shop_a.lat, shop_a.lng), (shop_b.lat, shop_b.lng), origin],
                )
            )

        # Cheapest goods subtotal first: travel is never negative, so once a
        # candidate's subtotal reaches the best split total found so far, no later
        # (pricier) candidate can beat it. Route lookups are skipped for those.
        split_candidates.sort(
            key=lambda candidate: (
                candidate[4],
                str(candidate[0].id),
                str(candidate[1].id),
            )
        )
        for candidate in split_candidates:
            shop_a, shop_b, lines_a, lines_b, subtotal, waypoints = candidate
            if best_total is not None and subtotal >= best_total:
                break
            route_result = route(waypoints)
            routing.add(route_result.source)
            travel = travel_cost(route_result.km, request.travel_mode)
            total = money(subtotal + travel)
            if best_total is None or total < best_total:
                best_total = total
                best_candidate = (
                    shop_a,
                    shop_b,
                    lines_a,
                    lines_b,
                    subtotal,
                    route_result.km,
                )

        if best_candidate is not None:
            shop_a, shop_b, lines_a, lines_b, subtotal, total_km = best_candidate
            travel = travel_cost(total_km, request.travel_mode)
            best_single_total = options[0].total_landed_cost_npr if options else None
            savings = (
                money(best_single_total - best_total)
                if best_single_total is not None and best_total is not None
                else 0.0
            )
            best_split = BestSplit(
                stops=(
                    SplitStop(
                        shop=_shop_card(shop_a),
                        lines=tuple(lines_a),
                        item_subtotal=money(sum(line.line_total for line in lines_a)),
                    ),
                    SplitStop(
                        shop=_shop_card(shop_b),
                        lines=tuple(lines_b),
                        item_subtotal=money(sum(line.line_total for line in lines_b)),
                    ),
                ),
                item_subtotal=subtotal,
                total_km=money(total_km),
                travel_cost=travel,
                total_landed_cost_npr=money(subtotal + travel),
                savings_npr=savings,
            )

    return BasketOptimizeResponse(
        results=tuple(options),
        partial_options=tuple(partial_options),
        best_split=best_split,
        routing="osrm" if routing == {"osrm"} else "haversine_fallback",
        count=len(options),
    )
