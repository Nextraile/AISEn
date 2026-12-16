"""Collection-health rules shared by startup (`_open_collection`) and `/ready`.

`check_collection` is the one place that decides what makes a Chroma
collection unusable for search: no documents, a non-cosine HNSW space, or
vectors built with a different embedding model. It returns data only; the
caller owns logging, because startup and the readiness probe report the same
problems in different shapes.
"""

from __future__ import annotations

from dataclasses import dataclass

from common.config import SETTINGS


@dataclass(frozen=True)
class CollectionHealth:
    """What `check_collection` observed, including the reasons it is unhappy."""

    documents: int
    metric: str | None
    problems: list[str]
    cause: Exception | None = None


def check_collection(collection) -> CollectionHealth:
    """Count documents, read metadata, and list every readiness problem.

    The problem strings are the `/ready` contract, so keep them verbatim.
    `cause` is the exception when collection access raised, so callers can log
    a traceback; it is never part of the `/ready` payload.
    """
    cause: Exception | None = None
    try:
        documents = collection.count()
        metadata = collection.metadata or {}
    except Exception as exc:  # noqa: BLE001 - readiness must report, not raise
        documents = 0
        metadata = {}
        cause = exc

    problems: list[str] = []
    if cause is not None:
        problems.append("collection unavailable")
    else:
        if documents == 0:
            problems.append(
                "collection is empty: run `python -m ingestion.ingest --all` (or the tools "
                "profile) before serving searches"
            )
        if metadata.get("hnsw:space") != "cosine":
            problems.append(
                "collection does not use hnsw:space=cosine: similarity scores "
                "are meaningless"
            )
        recorded_model = metadata.get("embedding_model")
        if recorded_model and recorded_model != SETTINGS.model_name:
            problems.append(
                f"collection was built with model '{recorded_model}' but "
                f"EMBEDDING_MODEL is '{SETTINGS.model_name}': re-run 'python -m ingestion.ingest --index'"
            )
    return CollectionHealth(
        documents=documents,
        metric=metadata.get("hnsw:space"),
        problems=problems,
        cause=cause,
    )
