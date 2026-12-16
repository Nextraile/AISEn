"""Tests for the collection-health rules in `service.readiness`.

Stub collections only: the module must not reach into ChromaDB or the
FastAPI app, and the tests pin the exact problem strings `/ready` emits.
"""

from __future__ import annotations

from service.search.readiness import CollectionHealth, check_collection


class _StubCollection:
    """Mirror the two collection reads `check_collection` makes."""

    def __init__(self, count: int, metadata: dict | None = None) -> None:
        self._count = count
        self.metadata = metadata

    def count(self) -> int:
        return self._count


class _RaisingCollection:
    metadata = None

    def count(self) -> int:
        raise RuntimeError("SECRET-DETAIL")


def test_empty_collection_reports_the_empty_problem() -> None:
    health = check_collection(_StubCollection(0, {"hnsw:space": "cosine"}))
    assert health == CollectionHealth(
        documents=0,
        metric="cosine",
        problems=[
            "collection is empty: run `python -m ingestion.ingest --all` (or the "
            "tools profile) before serving searches"
        ],
    )


def test_non_cosine_collection_reports_the_cosine_problem() -> None:
    health = check_collection(_StubCollection(3, {"hnsw:space": "l2"}))
    assert health.metric == "l2"
    assert health.problems == [
        "collection does not use hnsw:space=cosine: similarity scores are "
        "meaningless"
    ]


def test_model_mismatch_reports_the_model_problem() -> None:
    from common.config import SETTINGS

    health = check_collection(
        _StubCollection(
            3,
            {"hnsw:space": "cosine", "embedding_model": "some/other-model"},
        )
    )
    assert health.problems == [
        f"collection was built with model 'some/other-model' but "
        f"EMBEDDING_MODEL is '{SETTINGS.model_name}': re-run "
        "'python -m ingestion.ingest --index'"
    ]


def test_healthy_collection_reports_no_problems() -> None:
    from common.config import SETTINGS

    health = check_collection(
        _StubCollection(
            3,
            {"hnsw:space": "cosine", "embedding_model": SETTINGS.model_name},
        )
    )
    assert health == CollectionHealth(documents=3, metric="cosine", problems=[])


def test_collection_access_raises_reports_unavailable() -> None:
    health = check_collection(_RaisingCollection())
    assert health.documents == 0
    assert health.metric is None
    assert health.problems == ["collection unavailable"]
    assert isinstance(health.cause, RuntimeError)
    assert health.cause.args == ("SECRET-DETAIL",)
