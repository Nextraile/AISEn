"""Tests for `ingestion.index.delete`: removing records by OAI identifier."""

import pytest

from ingestion.index import build, delete, ids
from tests.support.index_fakes import FakeClient, FakeModel, _write_json


def test_delete_index_records_removes_only_existing_oai_ids(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    removed = delete.delete_index_records(
        ["oai:test:0", "oai:test:missing"],
        client=client,
    )

    assert removed == 1
    assert client.collection.count() == 1
    assert ids._record_id(
        {"oai_identifier": "oai:test:0"}
    ) not in client.collection.records


def test_delete_index_records_rejects_a_mismatched_embedding_model():
    client = FakeClient()
    client.collection.metadata = {
        "hnsw:space": "cosine",
        "id_scheme": ids.INDEX_ID_SCHEME,
        "embedding_model": "different-embedding-model",
    }

    with pytest.raises(ValueError, match="different embedding model"):
        delete.delete_index_records(["oai:test:withdrawn"], client=client)

    assert client.collection.count() == 0
