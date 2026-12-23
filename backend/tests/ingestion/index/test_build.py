"""Tests for `ingestion.index.build`: the full collection build."""

import json
import sys
import types

import pytest

from common.model_loader import LoadedModel
from ingestion.filter.version import filter_version
from ingestion.index import build, chroma, ids
from ingestion.support import settings as ingestion_settings
from tests.support.index_fakes import (
    CountingClient,
    CountingCollection,
    CountingModel,
    FakeClient,
    FakeEmbeddings,
    FakeModel,
    _refined,
    _write_json,
)


class StampCollection(CountingCollection):
    """A collection read back by a later run: it carries its own metadata."""

    def __init__(self, metadata=None):
        super().__init__()
        self.metadata = dict(metadata or {})


class ReopenClient(CountingClient):
    """A second run over the collection a finished build left behind.

    The collection keeps its rows and its metadata, so the only thing the run
    sees is what production would: no resume state, plus `corpus_hash` in the
    collection itself.
    """

    def get_or_create_collection(self, name, metadata):
        self.created_metadata = metadata
        return self.collection


def _stub_loader(monkeypatch, *, device="cpu", dtype="float32", window=(128, 512)):
    """Patch the one seam a build loads through and report what it was asked.

    A real build always loads the model, and the collection records the device,
    dtype and window the loader returned. A build handed `model=` cannot record
    them, and the up-to-date gate never matches a missing key, so these fixtures
    load through the seam the way production does.
    """
    calls = []

    def load(model_name, **kwargs):
        calls.append({"model_name": model_name, **kwargs})
        return LoadedModel(
            model=FakeModel(), device=device, dtype=dtype, window=window
        )

    monkeypatch.setattr(chroma, "load_embedding_model", load)
    return calls


def _build_finished_collection(tmp_path, monkeypatch, n=3):
    """A finished build: refined.json in tmp_path plus the client that built it."""
    json_path = _write_json(tmp_path, n=n)
    _stub_loader(monkeypatch)
    first = CountingClient()
    build.build_index(
        json_path=json_path,
        client=first,
        batch_size=2,
        temp_dir=tmp_path / "temp", backup=False
    )
    return first


def _completed(tmp_path, monkeypatch, n=3, mutate=None):
    """A finished build: its JSON, its collection, and a client reopened on it."""
    first = _build_finished_collection(tmp_path, monkeypatch, n=n)
    json_path = tmp_path / "refined.json"
    collection = StampCollection(first.created_metadata)
    collection.batches = [dict(batch) for batch in first.collection.batches]
    collection.records = {
        record_id: dict(record)
        for record_id, record in first.collection.records.items()
    }
    if mutate is not None:
        mutate(collection)
    return json_path, collection, ReopenClient(collection=collection)


def test_build_index_creates_cosine_collection_and_deletes_old_one(tmp_path):
    json_path = _write_json(tmp_path)

    client = FakeClient()
    total = build.build_index(
        json_path=json_path, batch_size=2, model=FakeModel(), client=client,
        temp_dir=tmp_path / "temp", backup=False
    )

    assert total == 3
    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert client.created_metadata["hnsw:space"] == "cosine"


def test_build_index_records_model_id_scheme_and_corpus_hash(tmp_path):
    json_path = _write_json(tmp_path)

    client = FakeClient()
    build.build_index(
        json_path=json_path, batch_size=2, model=FakeModel(), client=client,
        temp_dir=tmp_path / "temp", backup=False
    )

    assert client.created_metadata["embedding_model"] == ingestion_settings.SETTINGS.model_name
    assert client.created_metadata["id_scheme"] == ids.INDEX_ID_SCHEME
    assert client.created_metadata["corpus_hash"]


def test_build_index_inserts_in_batches_of_configured_size(tmp_path):
    json_path = _write_json(tmp_path)

    client = FakeClient()
    build.build_index(
        json_path=json_path, batch_size=2, model=FakeModel(), client=client,
        temp_dir=tmp_path / "temp", backup=False
    )

    assert [len(b["ids"]) for b in client.collection.batches] == [2, 1]
    assert client.collection.batches[0]["metadatas"][0]["creators"] == "A, B"
    assert client.collection.batches[0]["documents"][0] == "Judul 0. abstrak"


def test_build_index_tolerates_missing_collection(tmp_path):
    # First build: deleting a collection that does not exist is not an error.
    client = FakeClient(missing=True)
    assert build.build_index(
        json_path=_write_json(tmp_path), model=FakeModel(), client=client,
        temp_dir=tmp_path / "temp", backup=False
    ) == 3


def test_build_index_survives_null_creator_in_json(tmp_path):
    # JSON harvested by an older build can still contain nulls; rebuilding from
    # it must not crash after the model has already been loaded.
    data = [
        _refined(
            "Judul",
            "abstrak",
            creators=[None, "A"],
            url="http://x/1.pdf",
            date="2024",
        )
    ]
    json_path = tmp_path / "refined.json"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    assert client.collection.batches[0]["metadatas"][0]["creators"] == "A"


def test_build_index_rejects_empty_json(tmp_path):
    json_path = tmp_path / "clean.json"
    json_path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        build.build_index(
            json_path=json_path, model=FakeModel(), client=FakeClient(),
            temp_dir=tmp_path / "temp", backup=False
        )


def test_build_index_names_an_empty_refined_as_filter_keeping_nothing(tmp_path):
    # An all-rejected corpus is a legal ladder outcome, not a harvest failure.
    json_path = tmp_path / "refined.json"
    json_path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError) as excinfo:
        build.build_index(
            json_path=json_path, model=FakeModel(), client=FakeClient(), backup=False
        )

    message = str(excinfo.value)
    assert "filter kept no records" in message
    assert "--status" in message
    assert "--harvest first" not in message


def test_build_index_names_a_missing_corpus(tmp_path):
    missing_path = tmp_path / "never-created.json"
    with pytest.raises(ValueError) as excinfo:
        build.build_index(
            json_path=missing_path, model=FakeModel(), client=FakeClient(), backup=False
        )

    message = str(excinfo.value)
    assert str(missing_path) in message
    assert "--harvest first" in message


def test_index_resume_skips_rows_already_stored(tmp_path):
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    # First run dies after storing 2 of the 4 rows.
    first = CountingClient(fail_after=2)
    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=first,
            batch_size=2,
            temp_dir=temp, backup=False
    )

    # Second run: same corpus, so it continues. The collection survives and only
    # the missing rows are embedded and added.
    model = CountingModel()
    total = build.build_index(
        json_path=json_path,
        model=model,
        client=CountingClient(collection=first.collection, refuse_delete=True),
        batch_size=2,
        temp_dir=temp, backup=False
    )

    assert total == 4
    stored = [i for batch in first.collection.batches for i in batch["ids"]]
    expected = [
        ids._record_id(item)
        for item in json.loads(json_path.read_text(encoding="utf-8"))
    ]
    assert stored == expected
    # Only the two missing rows were added, and (because the first run had
    # finished encoding before it died) no document was embedded again.
    assert model.calls == []


def test_index_restarts_when_the_corpus_changed(tmp_path):
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            batch_size=2,
            temp_dir=temp, backup=False
    )

    # Same path, different content: `doc_2` may now be a different abstract, so
    # a partial collection cannot be topped up.
    _write_json(tmp_path, n=5)
    client = CountingClient()
    total = build.build_index(
        json_path=json_path, model=FakeModel(), client=client, temp_dir=temp, backup=False
    )

    assert total == 5
    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert [len(b["ids"]) for b in client.collection.batches] == [5]


def test_index_restarts_when_the_model_changed(tmp_path, ingest_settings):
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            batch_size=2,
            temp_dir=temp, backup=False
    )

    # A partial collection embedded with another model is not a prefix of this
    # build: the stored vectors and the query model would disagree.
    ingest_settings(model_name="other/model")
    client = CountingClient()
    total = build.build_index(
        json_path=json_path, model=FakeModel(), client=client, temp_dir=temp, backup=False
    )

    assert total == 4
    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_index_fresh_flag_clears_the_state(tmp_path):
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            batch_size=2,
            temp_dir=temp, backup=False
    )
    assert (temp / "index_state.json").exists()

    client = CountingClient()
    build.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        fresh=True,
        temp_dir=temp, backup=False
    )

    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    # The marker and the cache are gone once the build finishes, so a later run
    # cannot resume against a build that already completed.
    assert not (temp / "index_state.json").exists()
    assert not (temp / "index_vectors.npy").exists()


def test_successful_index_leaves_no_resume_state(tmp_path):
    json_path = _write_json(tmp_path)
    temp = tmp_path / "temp"

    build.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=CountingClient(),
        temp_dir=temp, backup=False
    )

    assert not (temp / "index_state.json").exists()
    assert not (temp / "index_vectors.npy").exists()


def test_build_index_skips_an_identical_stable_corpus(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    # The first build intentionally deletes/recreates the empty test collection.
    # Reset the observation so this assertion covers only the second invocation.
    client.deleted = None

    model = CountingModel()
    batches_before = len(client.collection.batches)
    total = build.build_index(
        json_path=json_path,
        model=model,
        client=client, backup=False
    )

    assert total == 2
    assert model.calls == []
    assert len(client.collection.batches) == batches_before
    assert client.deleted is None


def test_unchanged_corpus_does_not_encode_or_insert(tmp_path, monkeypatch):
    first = _build_finished_collection(tmp_path, monkeypatch, n=3)
    json_path = tmp_path / "refined.json"
    collection = first.collection
    client = ReopenClient(collection=collection)
    model = CountingModel()
    original_batches = list(collection.batches)

    total = build.build_index(json_path=json_path, model=model, client=client, backup=False)

    assert total == 3
    assert model.calls == []
    assert collection.batches == original_batches
    assert client.deleted is None


def test_up_to_date_logs_one_line(tmp_path, monkeypatch, caplog):
    first = _build_finished_collection(tmp_path, monkeypatch, n=3)
    json_path = tmp_path / "refined.json"
    client = ReopenClient(collection=first.collection)

    with caplog.at_level("INFO"):
        build.build_index(
            json_path=json_path, model=CountingModel(), client=client, backup=False
    )

    assert "index up to date" in caplog.text


def test_different_hash_rebuilds_the_collection(tmp_path, monkeypatch):
    json_path, collection, client = _completed(tmp_path, monkeypatch, n=3)
    before = len(collection.batches)
    # Different embedded text: the vectors are no longer the answer.
    data = json.loads(json_path.read_text(encoding="utf-8"))
    data[1]["description_normalized"] = "abstrak baru"
    json_path.write_text(json.dumps(data), encoding="utf-8")

    model = CountingModel()
    build.build_index(json_path=json_path, model=model, client=client, backup=False)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert model.calls  # embedded again
    assert [len(b["ids"]) for b in collection.batches[before:]] == [3]


def test_matching_hash_with_wrong_count_rebuilds(tmp_path, monkeypatch):
    # The metadata says this corpus, but rows are missing: not the fast path.
    json_path, collection, client = _completed(tmp_path, monkeypatch, n=4)
    missing_batch = collection.batches[-1]
    collection.delete(ids=missing_batch["ids"])
    collection.batches = collection.batches[:-1]  # one batch short
    before = len(collection.batches)
    assert collection.count() == 2

    model = CountingModel()
    build.build_index(json_path=json_path, model=model, client=client, backup=False)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert model.calls
    assert collection.batches[before:]


def test_missing_corpus_hash_falls_through(tmp_path, monkeypatch):
    # Legacy collections predate `corpus_hash`; they rebuild, not crash.
    def drop_hash(collection):
        collection.metadata.pop("corpus_hash")

    json_path, _, client = _completed(tmp_path, monkeypatch, n=3, mutate=drop_hash)
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_collection_without_metadata_falls_through(tmp_path, monkeypatch):
    # A collection created without any metadata has `.metadata is None`; reading
    # it as a dict must not raise, and must not be mistaken for a match.
    json_path, collection, client = _completed(tmp_path, monkeypatch, n=3)
    collection.metadata = None
    model = CountingModel()

    total = build.build_index(
        json_path=json_path, model=model, client=client, temp_dir=tmp_path / "temp", backup=False
    )

    # The fake collection appends instead of replacing, so its row count grows;
    # what matters is that `None` metadata did not raise and was not a match.
    assert total > 0
    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert model.calls  # rebuilt instead of taken as up to date


def test_up_to_date_clears_leftover_resume_state(tmp_path, monkeypatch):
    # A crash while writing the marker can leave resume state behind even though
    # the collection already matches: the fast path must not keep it.
    json_path, _, client = _completed(tmp_path, monkeypatch, n=3)
    temp = tmp_path / "temp"
    temp.mkdir(exist_ok=True)
    (temp / "index_state.json").write_text("{}", encoding="utf-8")
    (temp / "index_vectors.npy").write_bytes(b"")

    total = build.build_index(
        json_path=json_path, model=FakeModel(), client=client, temp_dir=temp, backup=False
    )

    assert total == 3
    assert not (temp / "index_state.json").exists()
    assert not (temp / "index_vectors.npy").exists()


def test_up_to_date_does_not_resolve_a_device(tmp_path, monkeypatch):
    # The fast path must stay torch-free: loading the model imports torch, and a
    # rerun over an unchanged corpus should not pay even that.
    json_path, _, client = _completed(tmp_path, monkeypatch, n=3)

    def explode(*args, **kwargs):
        raise AssertionError("the up-to-date path must not load the model")

    monkeypatch.setattr(chroma, "load_embedding_model", explode)

    assert build.build_index(json_path=json_path, client=client, backup=False) == 3


def test_build_index_loads_the_model_on_the_resolved_device(tmp_path, monkeypatch):
    json_path = _write_json(tmp_path)
    calls = _stub_loader(monkeypatch, device="cuda", dtype="float16")

    stats = {}
    total = build.build_index(
        json_path=json_path,
        client=CountingClient(),
        temp_dir=tmp_path / "temp",
        stats=stats, backup=False
    )

    assert total == 3
    # The build asks the shared loader; it never constructs the model itself.
    assert calls[0]["requested_device"] == ingestion_settings.SETTINGS.embed_device
    assert stats["device"] == "cuda"
    assert stats["embed_dtype"] == "float16"


def test_build_index_records_the_device_that_created_the_collection(
    tmp_path, monkeypatch
):
    json_path = _write_json(tmp_path)
    _stub_loader(monkeypatch, device="cuda", dtype="float16")

    client = CountingClient()
    build.build_index(
        json_path=json_path, client=client, temp_dir=tmp_path / "temp", backup=False
    )

    assert client.created_metadata["build_device"] == "cuda"


def test_build_index_logs_the_model_window(tmp_path, monkeypatch, caplog):
    json_path = _write_json(tmp_path)
    _stub_loader(monkeypatch, window=(128, 514))

    with caplog.at_level("INFO"):
        build.build_index(
            json_path=json_path, client=CountingClient(), temp_dir=tmp_path / "temp", backup=False
        )

    record = next(
        r for r in caplog.records if r.getMessage() == "embedding device"
    )
    assert record.extra_data["max_seq_length"] == 128
    assert record.extra_data["max_position_embeddings"] == 514


def test_build_index_passes_the_resolved_dtype(tmp_path, monkeypatch, ingest_settings):
    # A 4 GB card cannot hold bge-m3 in float32; the build must hand the
    # configured dtype to the loader and record what came back.
    json_path = _write_json(tmp_path)

    ingest_settings(embed_dtype="float16")
    calls = _stub_loader(monkeypatch, device="cuda", dtype="float16")

    client = CountingClient()
    build.build_index(
        json_path=json_path,
        client=client,
        temp_dir=tmp_path / "temp",
        backup=False,
    )

    assert calls[0]["requested_dtype"] == "float16"
    assert client.created_metadata["embed_dtype"] == "float16"


def test_build_index_applies_the_configured_window(tmp_path, monkeypatch, ingest_settings):
    # EMBED_MAX_SEQ_LENGTH overrides the model's own window so ingestion and the
    # API embed with the same truncation.
    json_path = _write_json(tmp_path)

    ingest_settings(embed_max_seq_length=512)
    calls = _stub_loader(monkeypatch)

    client = CountingClient()
    build.build_index(
        json_path=json_path,
        client=client,
        temp_dir=tmp_path / "temp",
        backup=False,
    )

    assert calls[0]["max_seq_length"] == 512
    assert client.created_metadata["embed_max_seq_length"] == 512


def test_build_records_dtype_and_window_in_metadata(tmp_path, monkeypatch):
    # The collection carries what the vectors were made with, so a served query
    # can be compared against it without a model in hand.
    json_path = _write_json(tmp_path)
    _stub_loader(monkeypatch, device="cuda", dtype="float16", window=(128, 512))

    client = CountingClient()
    build.build_index(
        json_path=json_path,
        client=client,
        temp_dir=tmp_path / "temp",
        backup=False,
    )

    metadata = client.created_metadata
    assert metadata["build_device"] == "cuda"
    assert metadata["embed_dtype"] == "float16"
    assert metadata["embed_max_seq_length"] == (
        ingestion_settings.SETTINGS.embed_max_seq_length
    )
    assert metadata["model_max_seq_length"] == 128
    assert metadata["model_max_position_embeddings"] == 512


def test_up_to_date_requires_matching_window(tmp_path, monkeypatch, ingest_settings):
    # A clamped or raised EMBED_MAX_SEQ_LENGTH changes the truncation, so the
    # vectors change with it while `corpus_hash` does not.
    json_path, collection, _ = _completed(tmp_path, monkeypatch, n=3)
    client = ReopenClient(collection=collection)

    ingest_settings(embed_max_seq_length=256)
    build.build_index(json_path=json_path, client=client, backup=False)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_legacy_collection_without_window_keys_rebuilds(tmp_path, monkeypatch):
    # A collection written before these keys existed cannot prove which window
    # its vectors used, so it rebuilds instead of being served as a match.
    json_path, collection, _ = _completed(tmp_path, monkeypatch, n=3)
    collection.metadata.pop("embed_max_seq_length")
    collection.metadata.pop("embed_dtype")
    client = ReopenClient(collection=collection)

    build.build_index(json_path=json_path, client=client, backup=False)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_build_index_with_a_passed_in_model_omits_build_device(tmp_path):
    # `device` is only bound when the build loads the model, so this path used to
    # be a NameError waiting to happen; it must simply leave the key out.
    json_path = _write_json(tmp_path)
    client = CountingClient()

    total = build.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        temp_dir=tmp_path / "temp", backup=False
    )

    assert total == 3
    assert "build_device" not in client.created_metadata


def test_build_index_stores_filter_version(tmp_path):
    client = FakeClient()
    build.build_index(
        json_path=_write_json(tmp_path),
        model=FakeModel(),
        client=client,
        backup=False,
    )
    assert (
        client.created_metadata["filter_version"]
        == filter_version()
    )
