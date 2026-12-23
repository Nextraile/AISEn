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
            "collection is empty: run `python -m ingestion --all` (or the "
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
        "'python -m ingestion --index'"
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


def test_dtype_mismatch_reports_the_dtype_problem() -> None:
    from common.config import EMBED_DTYPES, SETTINGS
    from common.device import concrete_dtype_name

    expected = concrete_dtype_name(SETTINGS.embed_dtype, "cpu")
    other = next(name for name in EMBED_DTYPES if name not in ("auto", expected))
    health = check_collection(
        _StubCollection(
            3,
            {"hnsw:space": "cosine", "embed_dtype": other},
        )
    )
    assert health.problems == [
        f"collection built embed_dtype '{other}' but "
        f"EMBED_DTYPE resolves '{expected}': re-run 'python -m ingestion --index'"
    ]


def test_window_mismatch_reports_the_window_problem() -> None:
    from common.config import SETTINGS

    recorded = SETTINGS.embed_max_seq_length + 1
    health = check_collection(
        _StubCollection(
            3,
            {"hnsw:space": "cosine", "embed_max_seq_length": recorded},
        )
    )
    assert health.problems == [
        f"collection built window {recorded} but "
        f"EMBED_MAX_SEQ_LENGTH {SETTINGS.embed_max_seq_length}: "
        "re-run 'python -m ingestion --index'"
    ]


def test_legacy_metadata_without_dtype_or_window_reports_no_problem() -> None:
    from common.config import SETTINGS

    health = check_collection(
        _StubCollection(
            3,
            {"hnsw:space": "cosine", "embedding_model": SETTINGS.model_name},
        )
    )
    assert health == CollectionHealth(documents=3, metric="cosine", problems=[])
