"""Ranking and result models shared by the search API and the ingestion CLI.

Lives apart from `app.py` so the ingestion CLI can reuse `rank_results` without
importing the FastAPI application (lifespan, request models, LLM configuration).
`app.py` imports these names back; nothing here may import `service.app` or
`ingestion`.
"""

from typing import Literal

from pydantic import BaseModel, Field


class SearchResult(BaseModel):
    rank: int  # 1-based position after threshold filtering
    score: float  # similarity, higher = close
    title: str
    authors: str
    abstract: str
    url: str
    date: str


class SearchResponse(BaseModel):
    query: str
    threshold: float
    count: int
    results: list[SearchResult]
    # full       : AI summary + journal list
    # list_only  : LLM failed, journal list only (reason in `summary_error`)
    # no_results : nothing passed the threshold, see `guidance`
    status: Literal["full", "list_only", "no_results"]
    summary: str | None = None  # citations are [n], n = `rank`
    summary_error: str | None = None  # message for the user; they retry manually
    # Best similarity found even though it missed the threshold. It tells apart
    # "threshold is very strict" from "the database is empty".
    best_score: float | None = None
    guidance: list[str] = Field(default_factory=list)


def metadata_text(metadata: dict | None, key: str) -> str:
    """Read one metadata field as a string, never raising.

    The metadata shape belongs to `ingestion/index.py` (see `_index_payload`); a single document missing a key,
    or carrying a non-string value, must not turn the whole search into a 500.
    """
    if not metadata:  # None or {} (document stored without metadata)
        return ""
    value = metadata.get(key)
    return "" if value is None else str(value)


def rank_results(
    metadatas: list, distances: list, min_similarity: float
) -> list[SearchResult]:
    """Filter by similarity and build the ranked result list.

    Shared with `index.query_demo()`, so `--query` reports exactly what
    GET /api/v1/journals would return.
    """
    results: list[SearchResult] = []
    for metadata, distance in zip(metadatas, distances):
        similarity = round(1.0 - distance, 6)  # rounded so comparisons are stable
        if similarity < min_similarity:
            continue
        results.append(
            SearchResult(
                rank=len(results) + 1,
                score=similarity,
                title=metadata_text(metadata, "title"),
                authors=metadata_text(metadata, "creators"),
                abstract=metadata_text(metadata, "description"),
                url=metadata_text(metadata, "url"),
                date=metadata_text(metadata, "date"),
            )
        )
    return results
