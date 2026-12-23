"""Tests for `ingestion.index.chroma`: the seam the index tests patch."""

from common.model_loader import LoadedModel
from ingestion.index import build, chroma
from ingestion.support import settings as ingestion_settings
from tests.support.index_fakes import (
    FakeClient,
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


def test_chroma_load_embedding_model_seam_is_the_patch_point(tmp_path, monkeypatch):
    """`build_index` loads the model through `chroma.load_embedding_model`.

    One loader serves ingestion and the API, so the package reaches it through
    this module and the tests replace it here rather than stubbing
    `sentence_transformers` at every call site.
    """
    json_path = _write_json(tmp_path)
    asked = []

    def load(model_name, **kwargs):
        asked.append((model_name, kwargs))
        return LoadedModel(
            model=FakeModel(), device="cuda", dtype="float16", window=(128, 512)
        )

    monkeypatch.setattr(chroma, "load_embedding_model", load)

    total = build.build_index(
        json_path=json_path,
        client=FakeClient(missing=True),
        temp_dir=tmp_path / "temp", backup=False
    )

    assert total == 3
    assert [name for name, _ in asked] == [ingestion_settings.SETTINGS.model_name]
    # The configured dtype and window travel through the seam, not around it.
    assert asked[0][1]["requested_dtype"] == ingestion_settings.SETTINGS.embed_dtype
    assert asked[0][1]["max_seq_length"] == (
        ingestion_settings.SETTINGS.embed_max_seq_length
    )
