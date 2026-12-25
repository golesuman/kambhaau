"""Short-lived, thread-safe in-process cache for repeated autocomplete queries.

Popular search terms repeat constantly in a small pilot catalog; a 15-second
TTL keeps price freshness reasonable while removing most database work. Each
Gunicorn worker owns its own bounded cache (max 512 entries, FIFO eviction), so
no additional service is needed. The TTL is read from
``settings.SEARCH_CACHE_TTL_SECONDS`` on each call; ``0`` disables the cache.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Hashable

from django.conf import settings

from services.search_service import SearchResponse

Key = tuple[Hashable, ...]
DEFAULT_TTL_SECONDS = 15.0
MAX_ENTRIES = 512


class SearchCache:
    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self.max_entries = max_entries
        self._entries: OrderedDict[Key, tuple[float, SearchResponse]] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def _ttl_seconds() -> float:
        return float(getattr(settings, "SEARCH_CACHE_TTL_SECONDS", DEFAULT_TTL_SECONDS))

    def get(self, key: Key) -> SearchResponse | None:
        if self._ttl_seconds() <= 0:
            return None
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, response = entry
            if time.monotonic() > expires_at:
                self._entries.pop(key, None)
                return None
            return response

    def set(self, key: Key, response: SearchResponse) -> None:
        ttl = self._ttl_seconds()
        if ttl <= 0:
            return
        with self._lock:
            if len(self._entries) >= self.max_entries:
                self._entries.popitem(last=False)
            self._entries[key] = (time.monotonic() + ttl, response)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


search_cache = SearchCache()
