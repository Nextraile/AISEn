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


def test_query_demo_loads_model_through_shared_loader(monkeypatch, caplog):
    from common.model_loader import LoadedModel
    from ingestion.index import chroma
    from ingestion.support import settings

    s = settings.get()
    calls = []
    window = (128, 512)

    def load(model_name, *, requested_device, requested_dtype, max_seq_length):
        calls.append(
            {
                "model_name": model_name,
                "requested_device": requested_device,
                "requested_dtype": requested_dtype,
                "max_seq_length": max_seq_length,
            }
        )
        return LoadedModel(
            model=FakeModel(), device="cpu", dtype="float32", window=window
        )

    monkeypatch.setattr(chroma, "load_embedding_model", load)
    with caplog.at_level("INFO", logger="aisen.ingest"):
        query.query_demo("x", min_similarity=0.53, collection=FakeQueryCollection())

    assert calls == [
        {
            "model_name": s.model_name,
            "requested_device": s.embed_device,
            "requested_dtype": s.embed_dtype,
            "max_seq_length": s.embed_max_seq_length,
        }
    ]
    # `query_demo` returns no model facts, so the window only leaves it on the
    # structured `embedding_device_resolved` log line.
    logged = next(
        r for r in caplog.records
        if getattr(r, "event", None) == "embedding_device_resolved"
    )
    assert logged.extra_data["max_seq_length"] == window[0]
    assert logged.extra_data["max_position_embeddings"] == window[1]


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
