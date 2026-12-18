"""Ranking and result models shared by the search API and the ingestion CLI.

Lives apart from `main.py` so the ingestion CLI can reuse `rank_results` without
importing the FastAPI application (lifespan, request models, LLM configuration).
`main.py` imports these names back; nothing here may import `service.main` or
`ingestion`.
"""

from pydantic import BaseModel


class SearchResult(BaseModel):
    rank: int  # 1-based position after threshold filtering
    score: float  # similarity, higher = close
    title: str
    authors: str
    abstract: str
    url: str
    date: str


def metadata_text(metadata: dict | None, key: str) -> str:
    """Read one metadata field as a string, never raising.

    The metadata shape belongs to `ingestion/index/ids.py` (see `_index_payload`); a single document missing a key,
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
