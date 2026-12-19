"""Tests for `ingestion.index.query`: the demo query path."""

from ingestion.index import query
from tests.support.index_fakes import FakeModel


class FakeQueryCollection:
    def query(self, query_embeddings, n_results, include):
        metadatas = [{"title": f"Judul {i}"} for i in range(3)]
        return {"metadatas": [metadatas], "distances": [[0.1, 0.2, 0.7]]}


def test_query_demo_uses_similarity_and_dense_rank():
    results = query.query_demo(
        "x",
        min_similarity=0.53,
        model=FakeModel(),
        collection=FakeQueryCollection(),
    )

    assert [item["rank"] for item in results] == [1, 2]
    assert [item["score"] for item in results] == [0.9, 0.8]


def test_query_demo_can_be_empty():
    results = query.query_demo(
        "x",
        min_similarity=0.95,
        model=FakeModel(),
        collection=FakeQueryCollection(),
    )
    assert results == []


def test_query_demo_matches_api_ranking():
    # The demo must report exactly what GET /api/v1/journals would return, so
    # both go through the same `ranking.rank_results` helper.
    from service.search.ranking import rank_results

    raw = FakeQueryCollection().query([], n_results=3, include=[])
    expected = [
        r.model_dump() for r in rank_results(raw["metadatas"][0], raw["distances"][0], 0.53)
    ]
    assert (
        query.query_demo(
            "x", min_similarity=0.53, model=FakeModel(), collection=FakeQueryCollection()
        )
        == expected
    )
