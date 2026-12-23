"""Tests for `ingestion.index.upsert`: incremental updates and the deletions."""

import json

import pytest

from common.device import concrete_dtype_name
from ingestion.filter.version import filter_version
from ingestion.index import build, chroma, ids, upsert
from ingestion.support import settings as ingestion_settings
from tests.support.index_fakes import (
    CountingModel,
    FakeClient,
    FakeModel,
    RecordingModel,
    _filtered_collection,
    _refined,
    _write_json,
)


def test_upsert_index_reembeds_only_the_changed_record(tmp_path):
    json_path = _write_json(tmp_path, n=3)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)
    original_ids = list(client.collection.records)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["description_normalized"] = "abstrak yang telah diperbarui"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = CountingModel()
    stats = {}
    updated = upsert.upsert_index(
        json_path=json_path,
        model=model,
        client=client,
        batch_size=10,
        stats=stats,
    )

    assert updated == 1
    assert model.calls == [["Judul 0. abstrak yang telah diperbarui"]]
    assert stats["updated"] == 1
    assert stats["unchanged"] == 2
    assert client.collection.records[original_ids[0]]["document"] == (
        "Judul 0. abstrak yang telah diperbarui"
    )


def test_upsert_index_inserts_only_the_new_record(tmp_path):
    json_path = _write_json(tmp_path, n=3)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)
    original_ids = list(client.collection.records)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data.append(_refined(
        "Judul baru",
        "abstrak baru",
        creators=["C"],
        url="http://x/new.pdf",
        date="2026",
        oai_identifier="oai:test:new",
        oai_datestamp="2026-11-29",
    ))
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = CountingModel()
    stats = {}
    updated = upsert.upsert_index(
        json_path=json_path,
        model=model,
        client=client,
        batch_size=10,
        stats=stats,
    )

    assert updated == 1
    assert model.calls == [["Judul baru. abstrak baru"]]
    assert client.collection.count() == 4
    assert client.collection.records[original_ids[0]]["document"] == "Judul 0. abstrak"


def test_upsert_index_refreshes_corpus_hash_for_following_full_index(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["description_normalized"] = "abstrak yang telah diperbarui"
    data.append(_refined(
        "Judul baru",
        "abstrak baru",
        creators=["C"],
        url="http://x/new.pdf",
        date="2026",
        oai_identifier="oai:test:new",
        oai_datestamp="2026-11-29",
    ))
    json_path.write_text(json.dumps(data), encoding="utf-8")

    upsert.upsert_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
    )

    expected_fingerprint = ids._corpus_fingerprint([
        f"{ids._record_id(item)}:{ids._index_payload(item)[1]['record_hash']}"
        for item in data
    ])
    assert client.collection.metadata["corpus_hash"] == expected_fingerprint

    # A subsequent full index sees the completed upsert as the current corpus
    # and must not delete the collection or re-embed its records.
    client.deleted = None
    batches_before = len(client.collection.batches)
    model = CountingModel()
    total = build.build_index(
        json_path=json_path,
        model=model,
        client=client, backup=False
    )

    assert total == len(data)
    assert model.calls == []
    assert client.deleted is None
    assert len(client.collection.batches) == batches_before


def test_upsert_index_updates_metadata_without_reembedding_text(tmp_path):
    json_path = _write_json(tmp_path, n=1)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)
    record_id = next(iter(client.collection.records))

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["creators"] = ["Author Baru"]
    data[0]["date"] = "2026"
    data[0]["oai_datestamp"] = "2026-11-29"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = CountingModel()
    stats = {}
    updated = upsert.upsert_index(
        json_path=json_path,
        model=model,
        client=client,
        stats=stats,
    )

    assert updated == 1
    assert model.calls == []
    assert stats["metadata_updated"] == 1
    assert stats["reembedded"] == 0
    stored = client.collection.records[record_id]["metadata"]
    assert stored["creators"] == "Author Baru"
    assert stored["date"] == "2026"


def test_upsert_index_skips_unchanged_records_without_loading_model(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    model = CountingModel()
    stats = {}
    updated = upsert.upsert_index(
        json_path=json_path,
        model=model,
        client=client,
        stats=stats,
    )

    assert updated == 0
    assert model.calls == []
    assert stats["unchanged"] == 2
    assert client.collection.count() == 2


def test_upsert_index_requires_an_existing_collection(tmp_path):
    json_path = _write_json(tmp_path, n=2)

    class MissingCollectionClient(FakeClient):
        def __init__(self):
            super().__init__()
            self.creation_attempted = False

        def get_collection(self, name):
            raise chroma.chromadb.errors.NotFoundError("missing collection")

        def get_or_create_collection(self, name, metadata):
            self.creation_attempted = True
            return super().get_or_create_collection(name, metadata)

    client = MissingCollectionClient()
    with pytest.raises(
        ValueError,
        match="collection does not exist.*run --index",
    ):
        upsert.upsert_index(
            json_path=json_path,
            model=FakeModel(),
            client=client,
        )

    assert not client.creation_attempted
    assert client.collection.count() == 0


def test_upsert_index_names_a_missing_corpus(tmp_path):
    missing_path = tmp_path / "never-created.json"
    with pytest.raises(ValueError) as excinfo:
        upsert.upsert_index(
            json_path=missing_path, model=FakeModel(), client=FakeClient()
        )

    message = str(excinfo.value)
    assert str(missing_path) in message
    assert "--harvest first" in message


def test_upsert_index_refuses_legacy_positional_collection(tmp_path):
    json_path = _write_json(tmp_path, n=2)

    class LegacyClient(FakeClient):
        def get_collection(self, name):
            self.collection.metadata = {
                "hnsw:space": "cosine",
                "embedding_model": ingestion_settings.SETTINGS.model_name,
            }
            return self.collection

    with pytest.raises(ValueError, match="positional IDs"):
        upsert.upsert_index(
            json_path=json_path,
            model=FakeModel(),
            client=LegacyClient(),
        )


def test_upsert_index_reports_the_rows_it_inserted(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data.append(_refined(
        "Judul baru",
        "abstrak baru",
        creators=["C"],
        url="http://x/new.pdf",
        date="2026",
        oai_identifier="oai:test:new",
        oai_datestamp="2026-11-29",
    ))
    json_path.write_text(json.dumps(data), encoding="utf-8")

    stats = {}
    upsert.upsert_index(
        json_path=json_path, model=FakeModel(), client=client, stats=stats
    )

    assert stats["updated"] == 1
    assert stats["added"] == 1


def test_upsert_index_unchanged_corpus_reports_nothing_added(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    stats = {}
    upsert.upsert_index(
        json_path=json_path, model=FakeModel(), client=client, stats=stats
    )

    assert stats["unchanged"] == 2
    assert stats["added"] == 0


def test_upsert_index_metadata_only_change_reports_nothing_added(tmp_path):
    json_path = _write_json(tmp_path, n=1)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["creators"] = ["Author Baru"]
    json_path.write_text(json.dumps(data), encoding="utf-8")

    stats = {}
    upsert.upsert_index(
        json_path=json_path, model=FakeModel(), client=client, stats=stats
    )

    # It updated an existing row; it inserted none.
    assert stats["metadata_updated"] == 1
    assert stats["added"] == 0


def test_upsert_index_names_an_empty_refined_as_filter_keeping_nothing(tmp_path):
    json_path = tmp_path / "refined.json"
    json_path.write_text("[]", encoding="utf-8")
    client = FakeClient()
    _filtered_collection(client, filter_version())

    with pytest.raises(ValueError) as excinfo:
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )

    message = str(excinfo.value)
    assert "filter kept no records" in message
    assert "--status" in message
    assert "carries no filter_version" not in message
    assert client.collection.records == {}


def test_upsert_refreshes_dublin_core_metadata_without_embedding(tmp_path):
    json_path = _write_json(tmp_path)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["dc_type"] = ["Article"]
    data[0]["sets"] = ["undip:article"]
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = RecordingModel()
    upsert.upsert_index(json_path=json_path, model=model, client=client)

    assert model.seen == []
    record_id = ids._record_id(data[0])
    stored = client.collection.records[record_id]["metadata"]
    assert stored["dc_type"] == "Article"
    assert stored["sets"] == "undip:article"


def test_upsert_refuses_a_filter_version_mismatch(tmp_path):
    json_path = _write_json(tmp_path)
    client = FakeClient()
    _filtered_collection(client, "some-other-version")

    with pytest.raises(ValueError, match="filter_version"):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )
    # Refused before anything was written.
    assert client.collection.records == {}


def test_upsert_refuses_a_window_mismatch(tmp_path):
    json_path = _write_json(tmp_path)
    client = FakeClient()
    _filtered_collection(client, filter_version())
    client.collection.metadata["embed_max_seq_length"] = (
        ingestion_settings.SETTINGS.embed_max_seq_length + 512
    )

    with pytest.raises(ValueError, match="embed_max_seq_length.*--index"):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )
    # Refused before anything was written.
    assert client.collection.records == {}


def test_upsert_refuses_a_collection_without_embed_max_seq_length(tmp_path):
    json_path = _write_json(tmp_path)
    client = FakeClient()
    _filtered_collection(client, filter_version())
    client.collection.metadata.pop("embed_max_seq_length")

    with pytest.raises(
        ValueError, match="does not record embed_max_seq_length.*--index"
    ):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )
    assert client.collection.records == {}


def test_upsert_refuses_a_recorded_embed_dtype_mismatch(tmp_path):
    json_path = _write_json(tmp_path)
    client = FakeClient()
    _filtered_collection(client, filter_version())
    resolved = concrete_dtype_name(ingestion_settings.SETTINGS.embed_dtype, "cpu")
    other = "float16" if resolved != "float16" else "float32"
    client.collection.metadata["embed_dtype"] = other

    with pytest.raises(ValueError, match="embed_dtype.*--index"):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )
    assert client.collection.records == {}


def test_upsert_refuses_a_collection_without_filter_version(tmp_path):
    json_path = _write_json(tmp_path)
    client = FakeClient()
    client.collection.metadata = {
        "hnsw:space": "cosine",
        "embedding_model": ingestion_settings.SETTINGS.model_name,
        "id_scheme": ids.INDEX_ID_SCHEME,
        "corpus_hash": "irrelevant",
    }

    with pytest.raises(ValueError, match="--index"):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )
    assert client.collection.records == {}


def test_upsert_reembeds_a_changed_content_hash(tmp_path):
    json_path = _write_json(tmp_path)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["description_normalized"] = "abstrak yang berubah total"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = RecordingModel()
    upsert.upsert_index(json_path=json_path, model=model, client=client)

    # The embedded text changed, so the row was re-embedded -- and only that row.
    assert model.seen == ["Judul 0. abstrak yang berubah total"]


def test_upsert_updates_metadata_only_without_embedding(tmp_path):
    json_path = _write_json(tmp_path)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )

    data = json.loads(json_path.read_text(encoding="utf-8"))
    # A display-only fix: `title_normalized` is untouched, so the embedded text
    # and therefore `content_hash` are unchanged; only `record_hash` moves.
    data[0]["title"] = "Judul Diperbaiki"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = RecordingModel()
    upsert.upsert_index(json_path=json_path, model=model, client=client)

    assert model.seen == []
    record_id = ids._record_id(data[0])
    assert client.collection.records[record_id]["metadata"]["title"] == "Judul Diperbaiki"


def test_upsert_deletes_rows_absent_from_refined_json(tmp_path):
    # 20 rows so removing one stays under the 10% mass-delete guard.
    json_path = _write_json(tmp_path, n=20)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )
    assert client.collection.count() == 20

    # One record becomes deleted and leaves `refined.json`; its vector must go.
    data = json.loads(json_path.read_text(encoding="utf-8"))
    data = data[:-1]
    json_path.write_text(json.dumps(data), encoding="utf-8")

    upsert.upsert_index(json_path=json_path, model=FakeModel(), client=client)

    assert client.collection.count() == len(data) == 19


def test_upsert_refuses_a_mass_deletion_without_the_flag(tmp_path):
    json_path = _write_json(tmp_path, n=10)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )
    before = dict(client.collection.records)

    # Six of ten are gone, and the one survivor's embedded text changed. Without
    # the guard running first, that survivor is re-embedded before the refusal.
    data = json.loads(json_path.read_text(encoding="utf-8"))[:4]
    data[0]["description_normalized"] = "abstrak yang berubah total"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match="--allow-mass-delete"):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )

    # The refusal is decided before any write, so nothing changed: the same ids
    # are present and no new `content_hash` landed.
    assert set(client.collection.records) == set(before)
    for record_id, record in before.items():
        assert (
            client.collection.records[record_id]["metadata"]["content_hash"]
            == record["metadata"]["content_hash"]
        )
    assert not [call for call in client.collection.calls if call[0] in {"upsert", "update", "delete"}]


def test_upsert_mass_delete_guard_uses_the_pre_upsert_count(tmp_path):
    # N=20 stored rows; `refined.json` keeps one of them and adds two new ones.
    # The deletion set is 19 of 20 (95%) -- over 10% of the collection as the
    # operator knows it, though 19 of the 22 rows this run would leave is 86%.
    json_path = _write_json(tmp_path, n=20)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )

    data = json.loads(json_path.read_text(encoding="utf-8"))[:1]
    data += [
        _refined(
            f"Judul tambahan {i}",
            "abstrak tambahan",
            creators=["C"],
            url=f"http://y/{i}.pdf",
            date="2024",
            oai_identifier=f"oai:test:extra:{i}",
            oai_datestamp="2026-11-28",
        )
        for i in range(2)
    ]
    json_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match="19 of 20"):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )


def test_upsert_refusal_issues_no_write_call(tmp_path):
    json_path = _write_json(tmp_path, n=10)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )
    client.collection.calls.clear()

    # A survivor whose metadata changed and one whose content changed: both
    # would write before the guard if the decision ran after the add/update pass.
    data = json.loads(json_path.read_text(encoding="utf-8"))[:2]
    data[0]["title"] = "Judul Diperbaiki"
    data[1]["description_normalized"] = "abstrak yang berubah total"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match="--allow-mass-delete"):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )

    writes = [call for call in client.collection.calls if call[0] in {"upsert", "update", "delete"}]
    assert writes == []


def test_upsert_allows_a_mass_deletion_with_the_flag(tmp_path):
    json_path = _write_json(tmp_path, n=10)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )

    data = json.loads(json_path.read_text(encoding="utf-8"))[:5]
    json_path.write_text(json.dumps(data), encoding="utf-8")

    upsert.upsert_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        allow_mass_delete=True,
    )

    assert client.collection.count() == 5


def test_upsert_deletes_exactly_to_the_corpus_size(tmp_path):
    # The post-condition: after an upsert, the collection holds exactly
    # one row per record in `refined.json`. 20 rows keeps the one deletion
    # under the mass-delete guard.
    json_path = _write_json(tmp_path, n=20)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data = data[:-1] + [_refined(
        "Judul baru",
        "abstrak baru",
        url="http://x/new.pdf",
        oai_identifier="oai:test:new",
        date="2024",
    )]
    json_path.write_text(json.dumps(data), encoding="utf-8")

    upsert.upsert_index(json_path=json_path, model=FakeModel(), client=client)

    assert client.collection.count() == len(data) == 20


def test_upsert_post_condition_failure_is_loud(tmp_path, monkeypatch):
    json_path = _write_json(tmp_path, n=20)
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=FakeModel(), client=client, backup=False
    )

    # A collection that silently fails to delete must not pass as success.
    monkeypatch.setattr(client.collection, "delete", lambda ids: None)
    data = json.loads(json_path.read_text(encoding="utf-8"))[:-1]
    json_path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match="post-condition"):
        upsert.upsert_index(
            json_path=json_path, model=FakeModel(), client=client
        )


def test_upsert_metadata_only_run_records_the_concrete_embed_dtype(tmp_path):
    json_path = _write_json(tmp_path, n=1)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    # A build that was handed a model never resolved a dtype, so the collection
    # starts without the key; the metadata-only upsert must still record one.
    assert "embed_dtype" not in client.collection.metadata

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["title"] = "Judul Diperbaiki"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = CountingModel()
    upsert.upsert_index(json_path=json_path, model=model, client=client)

    assert model.calls == []
    expected = concrete_dtype_name(
        ingestion_settings.SETTINGS.embed_dtype, "cpu"
    )
    assert client.collection.metadata["embed_dtype"] == expected


def test_upsert_gives_legacy_collection_metadata_the_embed_dtype_key(tmp_path):
    json_path = _write_json(tmp_path, n=1)
    client = FakeClient()
    _filtered_collection(client, filter_version())

    # Written before the key existed: every other required key is right.
    assert "embed_dtype" not in client.collection.metadata

    upsert.upsert_index(json_path=json_path, model=FakeModel(), client=client)

    assert client.collection.metadata["embed_dtype"] == concrete_dtype_name(
        ingestion_settings.SETTINGS.embed_dtype, "cpu"
    )


def test_upsert_keeps_the_other_metadata_keys_when_it_modifies(tmp_path):
    json_path = _write_json(tmp_path, n=1)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)
    before = dict(client.collection.metadata)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[0]["title"] = "Judul Diperbaiki"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    upsert.upsert_index(json_path=json_path, model=FakeModel(), client=client)

    # Chroma replaces the map, so every other key has to be passed back.
    after = client.collection.metadata
    assert after["hnsw:space"] == "cosine"
    assert after["embedding_model"] == before["embedding_model"]
    assert after["filter_version"] == before["filter_version"]
    assert after["id_scheme"] == before["id_scheme"]
    assert after["corpus_hash"]


def test_upsert_skips_modify_when_embed_dtype_is_already_correct(
    tmp_path, monkeypatch
):
    json_path = _write_json(tmp_path, n=1)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)
    collection = client.collection
    expected = concrete_dtype_name(ingestion_settings.SETTINGS.embed_dtype, "cpu")
    collection.metadata = {**collection.metadata, "embed_dtype": expected}
    corpus_hash_before = collection.metadata["corpus_hash"]

    calls = []
    original_modify = collection.modify

    def recording_modify(metadata=None, **kwargs):
        calls.append(metadata)
        original_modify(metadata=metadata, **kwargs)

    monkeypatch.setattr(collection, "modify", recording_modify)

    deletes = []
    original_delete = collection.delete

    def recording_delete(ids):
        deletes.append(list(ids))
        original_delete(ids)

    monkeypatch.setattr(collection, "delete", recording_delete)

    upserts = []
    original_upsert = collection.upsert

    def recording_upsert(ids, embeddings, metadatas, documents):
        upserts.append(list(ids))
        original_upsert(ids, embeddings, metadatas, documents)

    monkeypatch.setattr(collection, "upsert", recording_upsert)

    # `refined.json` is byte-identical to what the build embedded, so neither
    # the corpus fingerprint nor any record moved.
    upsert.upsert_index(json_path=json_path, model=FakeModel(), client=client)

    # The dtype already matches and the corpus fingerprint is the same, so
    # there is nothing to rewrite and the run is a true no-op.
    assert calls == []
    assert deletes == []
    assert upserts == []
    assert collection.metadata["corpus_hash"] == corpus_hash_before
