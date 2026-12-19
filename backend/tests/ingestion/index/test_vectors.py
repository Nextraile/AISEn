"""Tests for `ingestion.index.vectors`: chunked encode and the vector cache."""

from ingestion.index import build, vectors
from ingestion.support import durable
from tests.support.index_fakes import (
    CountingClient,
    CountingModel,
    FakeEmbeddings,
    FakeModel,
    _write_json,
)

import pytest


def test_encode_in_chunks_makes_one_call_per_chunk(tmp_path):
    # A single silent `encode` over 48k abstracts is the hang-looking phase this
    # logging exists to expose; chunking must actually split the calls.
    data = [
        f"document {i}" for i in range(5)
    ]
    model = CountingModel()

    encoded = vectors._encode_in_chunks(model, data, chunk_size=2)

    assert len(encoded) == 5
    assert [len(call) for call in model.calls] == [2, 2, 1]


def test_index_resume_after_the_encode_phase(tmp_path):
    # A crash during encoding leaves vectors on disk; the rerun must not start
    # the model again from scratch.
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    calls = []

    class DyingModel(FakeModel):
        def encode(self, documents, batch_size=64, show_progress_bar=False):
            calls.append(list(documents))
            if len(calls) > 1:
                raise KeyboardInterrupt("killed mid-encode")
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=DyingModel(),
            client=CountingClient(),
            embed_chunk_size=2,
            temp_dir=temp, backup=False
    )

    resumed_calls = []

    class ResumedModel(FakeModel):
        def encode(self, documents, batch_size=64, show_progress_bar=False):
            resumed_calls.append(list(documents))
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    client = CountingClient()
    total = build.build_index(
        json_path=json_path,
        model=ResumedModel(),
        client=client,
        embed_chunk_size=2,
        temp_dir=temp, backup=False
    )

    assert total == 4
    # Only the two documents whose chunk never finished were encoded.
    assert resumed_calls == [["Judul 2. abstrak", "Judul 3. abstrak"]]
    assert client.collection.count() == 4


def test_vector_cache_width_header_is_written_atomically(tmp_path, monkeypatch):
    # A torn `.width` file made `_cached_vectors` read `int("")` and return [],
    # discarding a finished encode cache. The header now goes through the same
    # atomic write as the rest of the state files.
    writes = []
    real_atomic_write = durable._atomic_write

    def spy(path, text):
        writes.append(path)
        real_atomic_write(path, text)

    monkeypatch.setattr(durable, "_atomic_write", spy)

    cache_path = tmp_path / "index_vectors.npy"
    vectors._append_vectors(cache_path, [[1.0, 0.0], [0.0, 1.0]])

    assert cache_path.with_name(cache_path.name + ".width") in writes
    assert (tmp_path / "index_vectors.npy.width").read_text(encoding="utf-8") == "2"
    assert list(tmp_path.glob("*.tmp")) == []
    assert cache_path.stat().st_size == 16
