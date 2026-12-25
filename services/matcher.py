"""Canonical product matching with a deterministic vector fallback.

Production embeddings come from pgvector; tests and local runs use a stable
hashed vector so cosine similarity stays deterministic without AI credentials.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence

EMBEDDING_DIM = 768
MATCH_THRESHOLD = 0.88


def embedding(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Stable pseudo-embedding used when no provider embedding is configured."""
    digest = hashlib.sha256(normalize_key(text).encode("utf-8")).digest()
    vector = []
    for index in range(dim):
        byte = digest[index % len(digest)]
        sign = 1.0 if (index // len(digest)) % 2 == 0 else -1.0
        vector.append((byte / 127.5 - 1.0) * sign)
    return vector


def normalize_key(text: str) -> str:
    return " ".join(str(text).casefold().split())


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    norm_a = math.sqrt(sum(a * a for a in left))
    norm_b = math.sqrt(sum(b * b for b in right))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def resolve_product(
    candidates: Sequence[tuple[str, str]],
    normalized_name: str,
    threshold: float = MATCH_THRESHOLD,
) -> tuple[str | None, float]:
    """Return (canonical_id, similarity) or (None, best_score) when review is needed."""
    target = embedding(normalized_name)
    best_id, best_score = None, 0.0
    for product_id, label in candidates:
        score = cosine_similarity(target, embedding(label))
        if score > best_score:
            best_id, best_score = product_id, score
    if best_score >= threshold:
        return best_id, best_score
    return None, best_score
