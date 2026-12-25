"""Redis GEO index tests (no live Redis or Postgres)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.geo import ShopGeoIndex
from services.optimizer import haversine_km


def parse_geosearch(
    args: tuple[object, ...],
) -> tuple[str, float, float, float, str, bool]:
    """Strictly parse the real Redis GEOSEARCH command emitted by ShopGeoIndex.

    Real syntax: ``GEOSEARCH key FROMLONLAT <lng> <lat> BYRADIUS <radius> <unit>
    WITHCOORD WITHDIST ASC``. Any stray token (e.g. a bogus ``FROMLAT``), wrong
    argument count, or missing clause is a hard test failure.
    """
    if len(args) != 11:
        raise AssertionError(f"GEOSEARCH expects 11 args, got {len(args)}: {args!r}")
    (
        command,
        key,
        from_token,
        lng,
        lat,
        radius_token,
        radius,
        unit,
        withcoord,
        withdraw,
        order,
    ) = args
    if command != "GEOSEARCH":
        raise AssertionError(f"unexpected command {command!r}")
    if from_token != "FROMLONLAT":
        raise AssertionError(f"expected FROMLONLAT, got {from_token!r}")
    if isinstance(lng, bool) or isinstance(lat, bool) or not isinstance(
        lng, (int, float)
    ) or not isinstance(lat, (int, float)):
        raise AssertionError(f"FROMLONLAT needs numeric lng lat, got {lng!r}, {lat!r}")
    if radius_token != "BYRADIUS":
        raise AssertionError(f"expected BYRADIUS, got {radius_token!r}")
    if isinstance(radius, bool) or not isinstance(radius, (int, float)):
        raise AssertionError(f"BYRADIUS needs a numeric radius, got {radius!r}")
    if unit not in {"m", "km", "ft", "mi"}:
        raise AssertionError(f"invalid GEOSEARCH unit {unit!r}")
    if withcoord != "WITHCOORD" or withdraw != "WITHDIST":
        raise AssertionError(
            f"expected WITHCOORD WITHDIST, got {withcoord!r} {withdraw!r}"
        )
    if order not in {"ASC", "DESC"}:
        raise AssertionError(f"expected ASC/DESC ordering, got {order!r}")
    return str(key), float(lng), float(lat), float(radius), str(unit), order == "ASC"


def test_geosearch_parser_rejects_stray_fromlat_token() -> None:
    with pytest.raises(AssertionError):
        parse_geosearch(
            (
                "GEOSEARCH",
                "k",
                "FROMLONLAT",
                85.3,
                "FROMLAT",
                27.6,
                "BYRADIUS",
                3.0,
                "km",
                "WITHCOORD",
                "WITHDIST",
            )
        )
    # Missing ordering token is also rejected.
    with pytest.raises(AssertionError):
        parse_geosearch(
            (
                "GEOSEARCH",
                "k",
                "FROMLONLAT",
                85.3,
                27.6,
                "BYRADIUS",
                3.0,
                "km",
                "WITHCOORD",
                "WITHDIST",
            )
        )


class FakePipeline:
    def __init__(self, hashes: dict[str, dict[str, str]]) -> None:
        self.hashes = hashes
        self.calls: list[str] = []
        self._queued: list[str] = []

    def hgetall(self, key: str) -> "FakePipeline":
        self.calls.append(key)
        self._queued.append(key)
        return self

    def execute(self) -> list[dict[str, str]]:
        results = [dict(self.hashes.get(key, {})) for key in self._queued]
        self._queued.clear()
        return results


class FakeRedis:
    """Mimics the redis-py sync response shape for GEOSEARCH (decode_responses=True)."""

    def __init__(
        self,
        raw: list[list[object]] | None = None,
        hashes: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.raw = (
            raw
            if raw is not None
            else [
                ["shop-a", "0.42", ["85.3210", "27.6710"]],
                ["shop-b", "1.75", ["85.3220", "27.6720"]],
            ]
        )
        self.hashes = (
            hashes
            if hashes is not None
            else {
                "kambhaau:shops:geo:meta:shop-a": {
                    "name": "Jawalakhel Mart",
                    "ward_or_area": "Jawalakhel",
                    "is_verified_merchant": "1",
                },
                "kambhaau:shops:geo:meta:shop-b": {
                    "name": "Kumaripati Kirana",
                    "ward_or_area": "",
                    "is_verified_merchant": "0",
                },
            }
        )
        self.command: tuple[object, ...] = ()
        self.parsed: tuple[str, float, float, float, str, bool] | None = None
        self.pipelines: list[FakePipeline] = []

    def execute_command(self, *args: object) -> list[list[object]]:
        self.command = args
        self.parsed = parse_geosearch(args)
        return [list(entry) for entry in self.raw]

    def pipeline(self) -> FakePipeline:
        pipeline = FakePipeline(self.hashes)
        self.pipelines.append(pipeline)
        return pipeline


def test_geosearch_command_uses_real_redis_syntax_and_maps_hits() -> None:
    client = FakeRedis()
    index = ShopGeoIndex(key="kambhaau:shops:geo", client=client)

    hits = index.nearby(27.671, 85.321, 3.0)

    # Exact real syntax, no stray FROMLAT token, with ASC ordering.
    assert client.command[0] == "GEOSEARCH"
    assert client.command[1] == "kambhaau:shops:geo"
    assert client.command[2] == "FROMLONLAT"
    assert client.command[3] == 85.321  # longitude
    assert client.command[4] == 27.671  # latitude
    assert client.command[5] == "BYRADIUS"
    assert client.command[6] == 3.0
    assert client.command[7] == "km"
    assert client.command[8:] == ("WITHCOORD", "WITHDIST", "ASC")
    assert len(client.command) == 11
    assert client.parsed == ("kambhaau:shops:geo", 85.321, 27.671, 3.0, "km", True)
    assert client.pipelines[0].calls == [
        "kambhaau:shops:geo:meta:shop-a",
        "kambhaau:shops:geo:meta:shop-b",
    ]
    assert [hit.id for hit in hits] == ["shop-a", "shop-b"]
    assert hits[0].name == "Jawalakhel Mart"
    assert hits[0].distance_km == 0.42
    assert hits[0].lat == 27.671
    assert hits[0].lng == 85.321
    assert hits[0].is_verified_merchant is True
    assert hits[1].is_verified_merchant is False
    assert hits[1].ward_or_area == ""


def test_hits_are_sorted_by_distance_then_id_even_if_redis_returns_unsorted() -> None:
    key = "kambhaau:shops:geo"
    ids = ["shop-far", "shop-b", "shop-a", "shop-near"]
    client = FakeRedis(
        raw=[
            ["shop-far", "1.75", ["85.3220", "27.6720"]],
            ["shop-b", "0.50", ["85.3215", "27.6715"]],
            ["shop-a", "0.50", ["85.3210", "27.6710"]],
            ["shop-near", "0.12", ["85.3205", "27.6705"]],
        ],
        hashes={
            f"{key}:meta:{shop_id}": {
                "name": shop_id,
                "ward_or_area": "",
                "is_verified_merchant": "0",
            }
            for shop_id in ids
        },
    )
    index = ShopGeoIndex(key=key, client=client)

    hits = index.nearby(27.67, 85.32, 3.0)

    # Distance ascending; equal distances (0.50) tie-broken by id ascending.
    assert [hit.id for hit in hits] == ["shop-near", "shop-a", "shop-b", "shop-far"]
    assert [hit.distance_km for hit in hits] == [0.12, 0.50, 0.50, 1.75]


class InMemoryPipeline:
    def __init__(self, redis: "InMemoryGeoRedis") -> None:
        self.redis = redis
        self.ops: list[tuple] = []

    def execute_command(self, *args: object) -> "InMemoryPipeline":
        self.ops.append(args)
        return self

    def hset(
        self,
        name: str,
        key: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> "InMemoryPipeline":
        self.ops.append(("HSET", name, mapping))
        return self

    def delete(self, *names: str) -> "InMemoryPipeline":
        self.ops.append(("DEL", names))
        return self

    def hgetall(self, name: str) -> "InMemoryPipeline":
        self.ops.append(("HGETALL", name))
        return self

    def execute(self) -> list[object]:
        results: list[object] = []
        for op in self.ops:
            if op[0] == "GEOADD":
                results.append(self.redis.execute_command(*op))
            elif op[0] == "HSET":
                self.redis.hashes[op[1]] = dict(op[2])
                results.append(1)
            elif op[0] == "DEL":
                for name in op[1]:
                    self.redis.geo.pop(name, None)
                results.append(1)
            elif op[0] == "HGETALL":
                results.append(dict(self.redis.hashes.get(op[1], {})))
        self.ops = []
        return results


class InMemoryGeoRedis:
    """Tiny in-memory GEOADD/GEOSEARCH/HSET implementation using the strict parser."""

    def __init__(self) -> None:
        self.geo: dict[str, dict[str, tuple[float, float]]] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    def execute_command(self, *args: object) -> object:
        if args[0] == "GEOADD":
            if len(args) != 5:
                raise AssertionError(f"GEOADD expects 5 args, got {args!r}")
            _, key, lng, lat, member = args
            self.geo.setdefault(str(key), {})[str(member)] = (
                float(lng),  # type: ignore[arg-type]
                float(lat),  # type: ignore[arg-type]
            )
            return 1
        if args[0] == "GEOSEARCH":
            key, lng, lat, radius_km, unit, ascending = parse_geosearch(args)
            if unit != "km":
                raise AssertionError(f"unsupported GEOSEARCH unit: {unit!r}")
            origin = (lat, lng)
            entries = self.geo.get(key, {})
            hits = []
            for member, (member_lng, member_lat) in entries.items():
                distance = haversine_km(origin, (member_lat, member_lng))
                if distance <= radius_km:
                    hits.append((distance, member, member_lat, member_lng))
            hits.sort(key=lambda hit: (hit[0], hit[1]), reverse=not ascending)
            return [
                [member, f"{distance:.3f}", [f"{member_lng:.4f}", f"{member_lat:.4f}"]]
                for distance, member, member_lat, member_lng in hits
            ]
        raise AssertionError(f"unexpected redis command: {args[0]}")

    def pipeline(self) -> InMemoryPipeline:
        return InMemoryPipeline(self)


def _shop(
    shop_id: str,
    name: str,
    ward: str,
    lat: float,
    lng: float,
    verified: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=shop_id,
        name=name,
        ward_or_area=ward,
        lat=lat,
        lng=lng,
        is_verified_merchant=verified,
    )


def test_add_shop_then_nearby_round_trip() -> None:
    client = InMemoryGeoRedis()
    index = ShopGeoIndex(client=client)
    index.add_shop("shop-a", "Jawalakhel Mart", "Jawalakhel", 27.671, 85.321, True)
    index.add_shop("shop-b", "Far Store", "Satdobato", 27.75, 85.40, False)

    hits = index.nearby(27.67, 85.32, 3.0)

    assert [hit.id for hit in hits] == ["shop-a"]
    hit = hits[0]
    assert hit.name == "Jawalakhel Mart"
    assert hit.ward_or_area == "Jawalakhel"
    assert hit.is_verified_merchant is True
    assert hit.distance_km == pytest.approx(0.16, abs=0.05)
    assert hit.lat == pytest.approx(27.671, abs=1e-4)
    assert hit.lng == pytest.approx(85.321, abs=1e-4)

    wide = index.nearby(27.70, 85.35, 15.0)
    assert {hit.id for hit in wide} == {"shop-a", "shop-b"}
    assert wide[0].id == "shop-a"  # ordered by distance ascending


def test_rebuild_replaces_index_contents() -> None:
    client = InMemoryGeoRedis()
    index = ShopGeoIndex(client=client)
    index.add_shop("stale", "Old Shop", "Old", 27.671, 85.321, True)

    count = index.rebuild(
        [
            _shop("shop-a", "A", "Jawalakhel", 27.671, 85.321),
            _shop("shop-b", "B", "", 27.672, 85.322, verified=False),
        ]
    )

    assert count == 2
    hits = index.nearby(27.67, 85.32, 3.0)
    assert [hit.id for hit in hits] == ["shop-a", "shop-b"]
    assert hits[1].ward_or_area == ""
    assert hits[1].is_verified_merchant is False


def test_empty_geosearch_returns_no_hits() -> None:
    index = ShopGeoIndex(client=InMemoryGeoRedis())
    assert index.nearby(27.67, 85.32, 3.0) == []
