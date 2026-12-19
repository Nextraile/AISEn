"""Sanity-check query over the index, using the API's ranking code."""

from __future__ import annotations

import logging

from common.model_window import model_windows
from service.search.ranking import rank_results
from ..support import settings
from . import chroma

log = logging.getLogger("aisen.ingest")


def query_demo(
    query: str,
    db_path: str | None = None,
    min_similarity: float | None = None,
    n_results: int | None = None,
    model=None,
    collection=None,
) -> list[dict]:
    """Sanity-check the index with the same ranking code as GET /api/v1/journals."""
    s = settings.get()
    db_path = db_path if db_path is not None else s.db_path
    min_similarity = min_similarity if min_similarity is not None else s.threshold_default
    n_results = n_results if n_results is not None else s.n_results
    if model is None:
        from sentence_transformers import SentenceTransformer

        device = chroma.resolve_device(s.embed_device)
        model = SentenceTransformer(s.model_name, device=device)
        effective, ceiling = model_windows(model)
        log.info(
            "embedding device",
            extra={"event": "embedding_device_resolved", "extra_data": {
                "requested": s.embed_device,
                "device": device,
                "max_seq_length": effective,
                "max_position_embeddings": ceiling,
            }},
        )

    if collection is None:
        client = chroma.chromadb.PersistentClient(path=db_path)
        collection = client.get_collection(s.collection_name)

    raw = collection.query(
        query_embeddings=[model.encode(query).tolist()],
        n_results=n_results,
        include=["metadatas", "distances"],
    )
    metadatas = raw["metadatas"][0] if raw["metadatas"] else []
    distances = raw["distances"][0] if raw["distances"] else []
    return [
        result.model_dump()
        for result in rank_results(metadatas, distances, min_similarity)
    ]
