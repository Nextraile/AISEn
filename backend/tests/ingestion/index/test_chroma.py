"""Tests for `ingestion.index.chroma`: the seam the index tests patch."""

from ingestion.index import build, chroma
from tests.support.index_fakes import (
    FakeClient,
    FakeEmbeddings,
    FakeModel,
    _write_json,
)


def test_chroma_persistent_client_seam_is_the_patch_point(tmp_path, monkeypatch):
    """`build_index` opens Chroma through `chroma.chromadb.PersistentClient`."""
    json_path = _write_json(tmp_path)
    client = FakeClient()
    monkeypatch.setattr(chroma.chromadb, "PersistentClient", lambda path: client)

    total = build.build_index(json_path=json_path, model=FakeModel(), backup=False)

    assert total == 3
    assert client.created_metadata["hnsw:space"] == "cosine"


def test_chroma_resolve_device_seam_is_the_patch_point(tmp_path, monkeypatch):
    """`build_index` resolves the device through `chroma.resolve_device`."""
    import sys
    import types

    json_path = _write_json(tmp_path)
    recorded = {}

    class RecordingTransformer:
        def __init__(self, name, device=None, **kwargs):
            recorded["device"] = device

        def encode(self, documents, batch_size=64, show_progress_bar=False):
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    monkeypatch.setattr(chroma, "resolve_device", lambda *a, **k: "cuda")
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=RecordingTransformer),
    )

    total = build.build_index(
        json_path=json_path,
        client=FakeClient(missing=True),
        temp_dir=tmp_path / "temp", backup=False
    )

    assert total == 3
    assert recorded["device"] == "cuda"
