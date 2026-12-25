"""Pure services: search scoring, UUIDv7 helper, matcher threshold, privacy, cache."""

from __future__ import annotations

import uuid

import pytest

from catalog.ids import new_uuid
from services.matcher import cosine_similarity, embedding, resolve_product
from services.privacy import purge_upload, redact_pii
from services.search_cache import SearchCache
from services.search_service import (
    SCORE_FLOOR,
    SearchResponse,
    normalize,
    product_score,
    rank_products,
    similarity,
)
from tests.conftest import product


def test_romanized_and_devanagari_aliases_match_rice() -> None:
    rice = product(
        "p1",
        "Jeera Masino Rice",
        ("jeera masino", "chaamal", "chamal", "जीरा मसिनो चामल"),
    )
    for query in ("jeera masino", "chaamal", "चामल", "जीरा मसिनो चामल"):
        assert product_score(query, rice) >= SCORE_FLOOR


def test_normalize_and_similarity_rules() -> None:
    assert normalize("  Jeera--Masino_Rice  ") == "jeera masino rice"
    assert similarity("chaamal", "chaamal") == 1.0
    assert similarity("cham", "chamal") == 0.95  # query inside candidate
    assert similarity("chamal rice", "chamal") == 0.9  # candidate inside query
    assert 0.0 < similarity("chaamal", "chamali") < 1.0
    assert similarity("chaamal", "") == 0.0


def test_rank_products_applies_floor_ordering_and_limit() -> None:
    exact = product("p-exact", "Chamal")
    substring = product("p-sub", "Chamal Rice")
    unrelated = product("p-unrelated", "Mustard Oil")

    ranked = rank_products("chamal", [unrelated, substring, exact], limit=2)

    assert [entry.id for _, entry in ranked] == ["p-exact", "p-sub"]
    assert [score for score, _ in ranked] == [1.0, 0.95]


def test_rank_products_filters_scores_below_floor() -> None:
    assert rank_products("zzzzzzzz", [product("p1", "Rice")], limit=5) == []
    assert product_score("zzzzzzzz", product("p1", "Rice")) < SCORE_FLOOR


def test_rank_products_matches_brand_and_name_ne() -> None:
    product_entry = product(
        "p1", "Rice", ("chaamal",), name_ne="जीरा मसिनो चामल", brand="Surya"
    )
    assert product_score("surya", product_entry) == 1.0
    assert product_score("चामल", product_entry) == 0.95


def test_uuid7_is_version_seven_and_parseable() -> None:
    value = new_uuid()
    assert value.version == 7
    assert isinstance(value, uuid.UUID)
    assert str(value).count("-") == 4
    assert new_uuid() != value


def test_embedding_cosine_and_match_threshold() -> None:
    candidates = [("p1", "rice 1 kg"), ("p2", "oil 1 l")]
    matched, score = resolve_product(candidates, "rice 1 kg")
    assert matched == "p1"
    assert score >= 0.88
    matched, score = resolve_product(candidates, "something unrelated")
    assert matched is None
    assert score < 0.88
    assert cosine_similarity(embedding("a"), embedding("a")) == pytest.approx(1.0)
    assert cosine_similarity(embedding("a"), embedding("a", dim=8)) == 0.0


def test_pii_redaction() -> None:
    text = "Caller 9841234567 PAN 123456789 mail me@test.com card 4111 1111 1111 1111"
    cleaned = redact_pii(text)
    assert "9841234567" not in cleaned
    assert "123456789" not in cleaned
    assert "test.com" not in cleaned
    assert "4111 1111" not in cleaned
    assert "REDACTED" in cleaned


def test_purge_upload_deletes_file(tmp_path) -> None:
    target = tmp_path / "raw-upload.webm"
    target.write_bytes(b"audio")
    purge_upload(target)
    assert not target.exists()
    purge_upload(target)  # idempotent on a missing file


def test_purge_upload_logs_failures(tmp_path, caplog) -> None:
    with caplog.at_level("WARNING"):
        purge_upload(tmp_path)  # a directory cannot be unlinked as a file
    assert "could not purge raw upload" in caplog.text


def test_models_expose_original_table_names() -> None:
    from catalog.models import (
        CanonicalProduct,
        IngestionJob,
        PriceHistory,
        Shop,
        ShopPrice,
        User,
    )

    assert {
        model._meta.db_table
        for model in (User, Shop, CanonicalProduct, ShopPrice, PriceHistory, IngestionJob)
    } == {
        "users",
        "shops",
        "canonical_products",
        "shop_prices",
        "price_history",
        "ingestion_jobs",
    }


def test_search_cache_respects_ttl_bounds_and_clear(settings) -> None:
    cache = SearchCache(max_entries=2)
    response = SearchResponse(query="q", results=())
    settings.SEARCH_CACHE_TTL_SECONDS = 0.0
    cache.set(("q",), response)
    assert cache.get(("q",)) is None  # TTL 0 disables the cache

    settings.SEARCH_CACHE_TTL_SECONDS = 15.0
    cache.set(("a",), response)
    cache.set(("b",), response)
    cache.set(("c",), response)  # evicts the oldest entry ("a")
    assert cache.get(("a",)) is None
    assert cache.get(("b",)) is response
    assert cache.get(("c",)) is response
    assert len(cache) == 2

    cache.clear()
    assert cache.get(("b",)) is None
