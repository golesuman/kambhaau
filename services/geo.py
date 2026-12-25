"""Redis GEO read index for nearby-shop discovery (sync client).

Redis is a derived read model: PostgreSQL remains authoritative. The index is
rebuilt by the deployment entrypoint (``manage.py rebuild_read_indexes``) and
written through by ``ShopQuerySet.register``; any Redis failure falls back to
``ShopQuerySet.nearby`` (PostGIS on PostgreSQL, haversine on SQLite).
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol

import redis
from django.conf import settings

DEFAULT_GEO_KEY = "kambhaau:shops:geo"


@dataclass(frozen=True)
class GeoHit:
    id: str
    name: str
    ward_or_area: str | None
    lat: float
    lng: float
    is_verified_merchant: bool
    distance_km: float


class RedisPipeline(Protocol):
    def execute_command(self, *args: object) -> Any: ...

    def hset(
        self,
        name: str,
        key: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> Any: ...

    def delete(self, *names: str) -> Any: ...

    def hgetall(self, name: str) -> Any: ...

    def execute(self) -> Any: ...


class RedisClient(Protocol):
    def execute_command(self, *args: object) -> Any: ...

    def pipeline(self) -> RedisPipeline: ...


class ShopGeoIndex:
    def __init__(
        self,
        url: str | None = None,
        *,
        key: str = DEFAULT_GEO_KEY,
        timeout: float = 0.2,
        client: RedisClient | None = None,
    ) -> None:
        self.key = key
        self.client: RedisClient = client or redis.Redis.from_url(
            url or getattr(settings, "REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
        )

    def _meta_key(self, shop_id: str) -> str:
        return f"{self.key}:meta:{shop_id}"

    def add_shop(
        self,
        shop_id: str,
        name: str,
        ward_or_area: str | None,
        lat: float,
        lng: float,
        is_verified_merchant: bool,
    ) -> None:
        pipe = self.client.pipeline()
        pipe.execute_command("GEOADD", self.key, lng, lat, shop_id)
        pipe.hset(
            self._meta_key(shop_id),
            mapping={
                "name": name,
                "ward_or_area": ward_or_area or "",
                "is_verified_merchant": "1" if is_verified_merchant else "0",
            },
        )
        pipe.execute()

    def rebuild(self, shops: list[Any]) -> int:
        pipe = self.client.pipeline()
        pipe.delete(self.key)
        for shop in shops:
            pipe.execute_command("GEOADD", self.key, shop.lng, shop.lat, shop.id)
            pipe.hset(
                self._meta_key(shop.id),
                mapping={
                    "name": shop.name,
                    "ward_or_area": shop.ward_or_area or "",
                    "is_verified_merchant": "1" if shop.is_verified_merchant else "0",
                },
            )
        pipe.execute()
        return len(shops)

    def nearby(self, lat: float, lng: float, radius_km: float) -> list[GeoHit]:
        # Real Redis syntax: GEOSEARCH key FROMLONLAT <lng> <lat> BYRADIUS <r> km
        # WITHCOORD WITHDIST ASC (FROMLONLAT takes longitude then latitude; there
        # is no separate FROMLAT token).
        raw = self.client.execute_command(
            "GEOSEARCH",
            self.key,
            "FROMLONLAT",
            lng,
            lat,
            "BYRADIUS",
            radius_km,
            "km",
            "WITHCOORD",
            "WITHDIST",
            "ASC",
        )
        if not raw:
            return []
        ids: list[str] = []
        distances: dict[str, float] = {}
        coords: dict[str, tuple[float, float]] = {}
        for member, distance, position in raw:
            shop_id = str(member)
            ids.append(shop_id)
            distances[shop_id] = float(distance)
            coords[shop_id] = (float(position[1]), float(position[0]))
        pipe = self.client.pipeline()
        for shop_id in ids:
            pipe.hgetall(self._meta_key(shop_id))
        metas = pipe.execute()
        hits = [
            GeoHit(
                id=shop_id,
                name=str(meta.get("name", shop_id)) if meta else shop_id,
                ward_or_area=str(meta.get("ward_or_area") or "") if meta else None,
                lat=coords[shop_id][0],
                lng=coords[shop_id][1],
                is_verified_merchant=bool(
                    meta and meta.get("is_verified_merchant") == "1"
                ),
                distance_km=distances[shop_id],
            )
            for shop_id, meta in zip(ids, metas)
        ]
        # Defensive: contract order is distance ascending, then shop id.
        hits.sort(key=lambda hit: (hit.distance_km, hit.id))
        return hits

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if close:
            close()


@lru_cache(maxsize=1)
def get_shop_geo_index() -> ShopGeoIndex:
    return ShopGeoIndex(
        getattr(settings, "REDIS_URL", "redis://localhost:6379/0"),
        key=getattr(settings, "REDIS_GEO_KEY", DEFAULT_GEO_KEY),
        timeout=getattr(settings, "REDIS_GEO_TIMEOUT_SECONDS", 0.2),
    )
