"""Pure bilingual autocomplete scoring (no database access).

``CanonicalProductQuerySet.search_ranked`` fetches overfetched candidates and
calls :func:`rank_products`. Helpers here operate on duck-typed model instances
(``name_en``, ``name_ne``, ``brand``, ``aliases``).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

SCORE_FLOOR = 0.25
# SQL ranking and Python's bilingual rescoring use different signals, so fetch
# more candidates than the page size before applying the final score cutoff.
OVERFETCH_FACTOR = 3


@dataclass(frozen=True)
class SearchResult:
    id: str
    name_en: str
    name_ne: str | None
    brand: str | None
    category: str
    unit_value: float
    unit_type: str
    score: float
    min_nearby_price_npr: float | None = None


@dataclass(frozen=True)
class SearchResponse:
    query: str
    results: tuple[SearchResult, ...]


def normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text).casefold()
    return re.sub(r"[\s\-_]+", " ", folded).strip()


def similarity(query: str, candidate: str) -> float:
    if not candidate:
        return 0.0
    a, b = normalize(query), normalize(candidate)
    if a == b:
        return 1.0
    if a and a in b:
        return 0.95
    if b and b in a:
        return 0.9
    return SequenceMatcher(None, a, b).ratio()


def product_score(query: str, product: Any) -> float:
    names = [product.name_en, product.name_ne or "", product.brand or ""]
    names.extend(product.aliases or ())
    return max((similarity(query, name) for name in names), default=0.0)


def rank_products(
    query: str, products: Iterable[Any], limit: int
) -> list[tuple[float, Any]]:
    """Score candidates, drop anything under the floor, sort (-score, name_en), cap."""
    scored = [(product_score(query, product), product) for product in products]
    scored = [(score, product) for score, product in scored if score >= SCORE_FLOOR]
    scored.sort(key=lambda entry: (-entry[0], entry[1].name_en))
    return scored[:limit]
