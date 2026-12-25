"""Redis GEO index tests (no live Redis or Postgres)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.geo import ShopGeoIndex
from services.optimizer import haversine_km


class FakePipeline:
    def __init__(self, responses: list[dict[str, str]]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def hgetall(self, key: str) -> "FakePipeline":
        self.calls.append(key)
        return self

    def execute(self) -> list[dict[str, str]]:
        return self.responses


class FakeRedis:
    """Mimics the redis-py sync response shape for GEOSEARCH (decode_responses=True)."""

    def __init__(self) -> None:
        self.command: tuple[object, ...] = ()
        self.responses = [
            {
                "name": "Jawalakhel Mart",
                "ward_or_area": "Jawalakhel",
                "is_verified_merchant": "1",
            },
            {
                "name": "Kumaripati Kirana",
                "ward_or_area": "",
                "is_verified_merchant": "0",
            },
        ]
        self.pipelines: list[FakePipeline] = []

    def execute_command(self, *args: object) -> list[list[object]]:
        self.command = args
        return [
            ["shop-a", "0.42", ["85.3210", "27.6710"]],
            ["shop-b", "1.75", ["85.3220", "27.6720"]],
        ]

    def pipeline(self) -> FakePipeline:
        pipeline = FakePipeline(self.responses)
        self.pipelines.append(pipeline)
        return pipeline


def test_geosearch_response_becomes_shop_records() -> None:
    client = FakeRedis()
    index = ShopGeoIndex(key="kambhaau:shops:geo", client=client)

    hits = index.nearby(27.671, 85.321, 3.0)

    assert client.command[0] == "GEOSEARCH"
    assert client.command[1] == "kambhaau:shops:geo"
    assert client.command[2] == "FROMLONLAT"
    assert client.command[3] == 85.321
    assert client.command[4] == "FROMLAT"
    assert client.command[5] == 27.671
    assert client.command[6:9] == ("BYRADIUS", 3.0, "km")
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
    """Tiny in-memory GEOADD/GEOSEARCH/HSET implementation for round-trip tests."""

    def __init__(self) -> None:
        self.geo: dict[str, dict[str, tuple[float, float]]] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    def execute_command(self, *args: object) -> object:
        if args[0] == "GEOADD":
            _, key, lng, lat, member = args
            self.geo.setdefault(str(key), {})[str(member)] = (float(lng), float(lat))  # type: ignore[arg-type]
            return 1
        if args[0] == "GEOSEARCH":
            key = str(args[1])
            lng, lat, radius_km = float(args[3]), float(args[5]), float(args[7])  # type: ignore[arg-type]
            origin = (lat, lng)
            hits = []
            for member, (member_lng, member_lat) in self.geo.get(key, {}).items():
                distance = haversine_km(origin, (member_lat, member_lng))
                if distance <= radius_km:
                    hits.append((distance, member, member_lat, member_lng))
            hits.sort(key=lambda hit: (hit[0], hit[1]))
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
