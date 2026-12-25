"""Rebuild optional derived read indexes (Redis GEO / Meilisearch).

Called once per deployment start by the container entrypoint before Gunicorn
spawns workers, and safe to run manually. No AppConfig.ready side effects.
"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Rebuild optional derived read indexes: the Redis GEO shop index when "
        "GEO_BACKEND=redis and the Meilisearch product index when "
        "SEARCH_BACKEND=meilisearch. Both are derived from the PostgreSQL primary."
    )

    def handle(self, *args: object, **options: object) -> None:
        self._rebuild_geo_index()
        self._rebuild_meili_index()

    def _rebuild_geo_index(self) -> None:
        if settings.GEO_BACKEND != "redis":
            self.stdout.write(
                "GEO_BACKEND is not redis; skipping Redis GEO index rebuild"
            )
            return
        from catalog.models import Shop
        from services.geo import get_shop_geo_index

        index = get_shop_geo_index()
        try:
            count = Shop.objects.rebuild_geo_index()
        finally:
            index.close()
        self.stdout.write(f"Rebuilt Redis GEO index with {count} shops")

    def _rebuild_meili_index(self) -> None:
        if settings.SEARCH_BACKEND != "meilisearch":
            self.stdout.write(
                "SEARCH_BACKEND is not meilisearch; skipping Meilisearch index sync"
            )
            return
        from catalog.models import CanonicalProduct
        from services.meili import get_meili_index

        # Read indexes are derived from the authoritative primary, never a replica.
        products = list(
            CanonicalProduct.objects.using("default")
            .all()
            .order_by("name_en")[:50_000]
        )
        index = get_meili_index()
        try:
            count = index.rebuild(products)
        finally:
            index.close()
        self.stdout.write(f"Meilisearch indexed {count} products")
