"""Meilisearch client mapping, lazy readiness probe and index-sync tests."""

from __future__ import annotations

from services.meili import INDEX, MeiliProductIndex
from tests.conftest import product


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: dict | None = None) -> None:
        self.status_code = status_code
        self.payload = payload or {}

    def json(self) -> dict:
        return self.payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"unexpected HTTP {self.status_code}")


class FakeClient:
    def __init__(self) -> None:
        self.path = ""
        self.payload: dict = {}
        self.get_paths: list[str] = []

    def get(self, path: str) -> FakeResponse:
        self.get_paths.append(path)
        return FakeResponse(200, {})

    def post(self, path: str, json: dict) -> FakeResponse:
        self.path = path
        self.payload = json
        return FakeResponse(
            200,
            {
                "hits": [
                    {
                        "id": "018570bb-4a7d-7c7e-8df4-6d47afd8c8fc",
                        "name_en": "Jeera Masino Rice",
                        "name_ne": "जीरा मसिनो चामल",
                        "brand": None,
                        "category": "rice_grains",
                        "unit_value": 1.0,
                        "unit_type": "kg",
                        "aliases": ["chaamal", "jeera masino"],
                    }
                ]
            },
        )


def test_meili_hits_map_to_unsaved_product_models() -> None:
    client = FakeClient()
    index = MeiliProductIndex(client=client)

    hits = index.search("chaamal", 5)

    assert client.path == f"/indexes/{INDEX}/search"
    assert client.payload["q"] == "chaamal"
    assert client.payload["limit"] == 5
    assert hits is not None
    assert hits[0].name_en == "Jeera Masino Rice"
    assert hits[0].aliases == ["chaamal", "jeera masino"]
    assert hits[0].unit_value == 1.0


def test_meili_readiness_is_probed_lazily_once_per_process() -> None:
    client = FakeClient()
    index = MeiliProductIndex(client=client)

    assert index.is_ready() is True
    assert index.is_ready() is True

    assert client.get_paths == [f"/indexes/{INDEX}"]


def test_meili_missing_index_probe_is_not_ready() -> None:
    class MissingIndexClient:
        def get(self, path: str) -> FakeResponse:
            return FakeResponse(404, {})

    assert MeiliProductIndex(client=MissingIndexClient()).is_ready() is False


def test_meili_probe_failure_is_not_ready() -> None:
    class BrokenClient:
        def get(self, path: str) -> FakeResponse:
            raise RuntimeError("meili down")

    assert MeiliProductIndex(client=BrokenClient()).is_ready() is False


def test_missing_index_search_returns_none() -> None:
    class MissingIndexClient:
        def post(self, path: str, json: dict) -> FakeResponse:
            return FakeResponse(404, {})

    index = MeiliProductIndex(client=MissingIndexClient())
    assert index.search("chaamal", 5) is None


class SyncFakeClient:
    """Minimal Meilisearch admin surface for rebuild(): create, settings, docs, tasks."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.index_created = False

    def get(self, path: str) -> FakeResponse:
        self.calls.append(("GET", path, None))
        if path == f"/indexes/{INDEX}":
            return FakeResponse(200 if self.index_created else 404, {})
        if path.startswith("/tasks/"):
            return FakeResponse(200, {"status": "succeeded"})
        return FakeResponse(404, {})

    def post(self, path: str, json: object) -> FakeResponse:
        self.calls.append(("POST", path, json))
        if path == "/indexes":
            self.index_created = True
        return FakeResponse(200, {"taskUid": len(self.calls)})

    def patch(self, path: str, json: object) -> FakeResponse:
        self.calls.append(("PATCH", path, json))
        return FakeResponse(200, {"taskUid": len(self.calls)})


def test_rebuild_creates_index_applies_settings_and_uploads_documents() -> None:
    client = SyncFakeClient()
    index = MeiliProductIndex(client=client)
    products = [
        product("p1", "Rice", ("chaamal",), name_ne="चामल"),
        product("p2", "Oil", name_ne="", brand="Surya", unit_type="l"),
    ]

    count = index.rebuild(products)

    assert count == 2
    assert index.is_ready() is True
    assert ("POST", "/indexes", {"uid": INDEX, "primaryKey": "id"}) in client.calls
    settings_call = next(call for call in client.calls if call[0] == "PATCH")
    assert settings_call[1] == f"/indexes/{INDEX}/settings"
    settings_payload = settings_call[2]
    assert settings_payload["searchableAttributes"] == [
        "name_en",
        "name_ne",
        "aliases",
        "brand",
        "category",
    ]
    assert settings_payload["filterableAttributes"] == ["category", "unit_type"]
    documents_call = next(
        call for call in client.calls if call[0] == "POST" and call[1].endswith("/documents")
    )
    assert documents_call[1] == f"/indexes/{INDEX}/documents"
    documents = documents_call[2]
    assert len(documents) == 2
    assert documents[0]["aliases"] == ["chaamal"]
    assert documents[0]["name_ne"] == "चामल"
    assert documents[1]["name_ne"] == ""
    assert documents[1]["brand"] == "Surya"
