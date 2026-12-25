"""Unit tests for the primary/replica router (no database needed)."""

from __future__ import annotations

import pytest
from django.contrib.contenttypes.models import ContentType

from catalog.models import (
    CanonicalProduct,
    IngestionJob,
    PriceHistory,
    Shop,
    ShopPrice,
    User,
)
from config.routers import PrimaryReplicaRouter


@pytest.fixture
def router() -> PrimaryReplicaRouter:
    return PrimaryReplicaRouter()


@pytest.mark.parametrize(
    "model", [CanonicalProduct, Shop, ShopPrice, PriceHistory]
)
def test_catalog_read_models_route_to_replica(router, model) -> None:
    assert router.db_for_read(model) == "replica"


@pytest.mark.parametrize("model", [User, IngestionJob, ContentType])
def test_other_models_route_to_primary(router, model) -> None:
    assert router.db_for_read(model) == "default"


@pytest.mark.parametrize(
    "model",
    [CanonicalProduct, Shop, ShopPrice, PriceHistory, User, IngestionJob, ContentType],
)
def test_writes_always_route_to_primary(router, model) -> None:
    assert router.db_for_write(model) == "default"
    assert router.db_for_write(model, using="replica") == "default"
    instance = model()
    instance._state.db = "replica"
    assert router.db_for_write(model, instance=instance) == "default"


def test_read_respects_instance_hint(router) -> None:
    primary_instance = Shop()
    primary_instance._state.db = "default"
    replica_instance = Shop()
    replica_instance._state.db = "replica"
    unsaved = Shop()  # _state.db is None

    assert router.db_for_read(Shop, instance=primary_instance) == "default"
    assert router.db_for_read(Shop, instance=replica_instance) == "replica"
    assert router.db_for_read(Shop, instance=unsaved) == "replica"
    # The instance hint wins even for models that normally route to primary.
    user_on_replica = User()
    user_on_replica._state.db = "replica"
    assert router.db_for_read(User, instance=user_on_replica) == "replica"


def test_read_respects_using_hint(router) -> None:
    assert router.db_for_read(Shop, using="default") == "default"
    assert router.db_for_read(Shop, using="replica") == "replica"


def test_explicit_using_hint_beats_instance_hint(router) -> None:
    primary_instance = Shop()
    primary_instance._state.db = "default"
    replica_instance = Shop()
    replica_instance._state.db = "replica"

    assert (
        router.db_for_read(Shop, using="replica", instance=primary_instance)
        == "replica"
    )
    assert (
        router.db_for_read(Shop, using="default", instance=replica_instance)
        == "default"
    )


def test_allow_migrate_only_primary(router) -> None:
    assert router.allow_migrate("default", "catalog") is True
    assert router.allow_migrate("replica", "catalog") is False
    assert router.allow_migrate("default", "contenttypes", "contenttype") is True
    assert router.allow_migrate("replica", "contenttypes", "contenttype") is False
    # RunPython / RunSQL migrations pass model_name=None for unrelated apps.
    assert router.allow_migrate("default", "catalog", None) is True
    assert router.allow_migrate("replica", "catalog", None) is False


def test_allow_relation_only_between_known_aliases(router) -> None:
    left = Shop()
    left._state.db = "default"
    right = Shop()
    right._state.db = "replica"
    other = Shop()
    other._state.db = "other"

    assert router.allow_relation(left, right) is True
    assert router.allow_relation(left, other) is None
