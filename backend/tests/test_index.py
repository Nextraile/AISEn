import json
import sys
import types
from contextlib import nullcontext

import pytest

from ingestion.index import backup as backup_module, build, chroma, delete, ids, query, state, upsert, vectors
from ingestion.filter.version import filter_version
from ingestion.cli import main as ingest
from ingestion.support import durable, settings as ingestion_settings

# ---------- main --index / --sync integration ----------
def test_main_sync_uses_real_upsert_index(tmp_path, monkeypatch, ingest_settings):
    from pathlib import Path

    data_dir = tmp_path / "data"
    (data_dir / "temp").mkdir(parents=True)
    # `--sync` refuses `--json` overrides, so the corpus must be the configured
    # one and, for the index, the derived default: `TEMP_DIR/refined.json`.
    json_path = _write_json(data_dir / "temp", n=2)
    db_path = tmp_path / "vector_db"
    settings = ingest_settings(
        ingest_json_path=str(json_path),
        db_path=str(db_path),
        temp_dir=str(data_dir / "temp"),
    )

    client = FakeClient()
    build.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        temp_dir=settings.temp_dir, backup=False
    )

    def fake_incremental_harvest(**kwargs):
        # Stage 1 appends raw records to `harvested.jsonl` and no longer rewrites
        # the corpus file; simulate the downstream reindex by editing the corpus
        # `upsert_index` reads, which is what this test is really about.
        items = json.loads(json_path.read_text(encoding="utf-8"))
        items[0]["date"] = "2025"
        json_path.write_text(json.dumps(items), encoding="utf-8")
        return {
            "deleted_identifiers": [],
            "records_seen": 1,
            "records_added": 0,
            "records_removed": 0,
            "tombstones": 0,
            "invalid": 0,
            "skipped": 0,
            "from": "2026-11-27",
            "until": "2026-11-29",
            "granularity": "YYYY-MM-DD",
        }

    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    monkeypatch.setattr(ingest, "incremental_harvest", fake_incremental_harvest)
    monkeypatch.setattr(
        chroma.chromadb, "PersistentClient", lambda path: client
    )
    monkeypatch.setattr(ingest, "_clear_sync_failure", lambda: None)
    run_summary = {}
    monkeypatch.setattr(
        ingest, "_write_run_summary", lambda **kwargs: run_summary.update(kwargs)
    )

    assert ingest.main(["--sync"]) == 0

    updated_items = json.loads(json_path.read_text(encoding="utf-8"))
    updated_id = ids._record_id(updated_items[0])
    stored_metadata = client.collection.records[updated_id]["metadata"]
    assert stored_metadata["date"] == "2025"
    assert run_summary["counts"]["documents_metadata_updated"] == 1
    assert run_summary["counts"]["documents_reembedded"] == 0
    assert client.collection.count() == 2


# ---------- ingest history metrics ----------
def _index_settings(tmp_path, monkeypatch, client, ingest_settings, n=3):
    """A corpus, a fake Chroma client, and a fake model for `main --index`.

    `--index` calls `build_index` without a model, so without the stub it would
    load the real `SentenceTransformer` and download weights.

    `history.json` is written under `TEMP_DIR`, so the corpus sits in `data/`
    and only its name says which stage produced it — `refined.json` is the
    filter's output, which is what the index reads.
    """
    class FakeTransformer:
        def __init__(self, name, device=None):
            pass

        def encode(self, documents, batch_size=64, show_progress_bar=False):
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    data_dir = tmp_path / "data"
    (data_dir / "temp").mkdir(parents=True)
    # `--index` passes no `--json`, so `build_index` reads the derived default:
    # `TEMP_DIR/refined.json`, the filter's output.
    json_path = _write_json(data_dir / "temp", n=n)
    ingest_settings(
        ingest_json_path=str(json_path),
        db_path=str(tmp_path / "vector_db"),
        temp_dir=str(data_dir / "temp"),
    )
    monkeypatch.setattr(chroma.chromadb, "PersistentClient", lambda path: client)
    # These tests are about the history counts: no weights, and no torch import.
    monkeypatch.setattr(chroma, "resolve_device", lambda *a, **k: "cpu")
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=FakeTransformer),
    )
    return json_path, data_dir

def test_index_run_records_how_many_rows_it_added(tmp_path, monkeypatch, ingest_settings):
    _, data_dir = _index_settings(tmp_path, monkeypatch, FakeClient(), ingest_settings)

    assert ingest.main(["--index"]) == 0

    # `history.json` lives under `TEMP_DIR`, beside the pipeline artifacts.
    entry = json.loads((data_dir / "temp" / "history.json").read_text(encoding="utf-8"))
    # `documents_indexed` is the collection size; `documents_added` is what this
    # run inserted into it.
    assert entry["documents_indexed"] == 3
    assert entry["documents_added"] == 3


def test_up_to_date_index_run_records_zero_added(tmp_path, monkeypatch, ingest_settings):
    _, data_dir = _index_settings(tmp_path, monkeypatch, FakeClient(), ingest_settings)

    assert ingest.main(["--index"]) == 0
    assert ingest.main(["--index"]) == 0

    first, second = [
        json.loads(line)
        for line in (data_dir / "temp" / "history.json").read_text(encoding="utf-8").splitlines()
    ]
    assert first["documents_added"] == 3
    # The second run lands on the same total without inserting anything.
    assert second["documents_indexed"] == 3
    assert second["documents_added"] == 0

# ---------- index ----------
# Every fake corpus here is a `refined.json` element: the original display pair
# plus the converged pair stage 3 wrote. `_index_payload` embeds the normalized
# pair and keeps the original in metadata, so a fixture with only `title` /
# `description` would exercise the wrong text.
def _refined(title, description, **extra):
    item = {
        "title": title,
        "description": description,
        "title_normalized": title,
        "description_normalized": description,
        "filter_version": filter_version(),
    }
    item.update(extra)
    return item


class FakeEmbeddings(list):
    def tolist(self):
        return list(self)


class FakeModel:
    def encode(self, documents, batch_size=64, show_progress_bar=False):
        return FakeEmbeddings([[1.0, 0.0] for _ in documents])


class FakeCollection:
    def __init__(self):
        self.metadata = {"hnsw:space": "cosine"}
        self.batches = []
        self.records = {}
        self.calls = []

    def _record(self, name, ids):
        self.calls.append((name, list(ids)))

    def add(self, ids, embeddings, metadatas, documents):
        self._record("add", ids)
        self.batches.append({"ids": ids, "metadatas": metadatas, "documents": documents})
        for record_id, embedding, metadata, document in zip(
            ids, embeddings, metadatas, documents
        ):
            if record_id in self.records:
                raise ValueError(f"duplicate ID: {record_id}")
            self.records[record_id] = {
                "embedding": embedding,
                "metadata": metadata,
                "document": document,
            }

    def upsert(self, ids, embeddings, metadatas, documents):
        self._record("upsert", ids)
        self.batches.append({"ids": ids, "metadatas": metadatas, "documents": documents})
        for record_id, embedding, metadata, document in zip(
            ids, embeddings, metadatas, documents
        ):
            self.records[record_id] = {
                "embedding": embedding,
                "metadata": metadata,
                "document": document,
            }

    def update(self, ids, metadatas):
        self._record("update", ids)
        for record_id, metadata in zip(ids, metadatas):
            if record_id not in self.records:
                raise ValueError(f"unknown ID: {record_id}")
            self.records[record_id]["metadata"] = metadata

    def delete(self, ids):
        self._record("delete", ids)
        for record_id in ids:
            self.records.pop(record_id, None)

    def get(self, ids=None, include=None):
        selected = list(self.records) if ids is None else [
            record_id for record_id in ids if record_id in self.records
        ]
        result = {"ids": selected}
        if include and "metadatas" in include:
            result["metadatas"] = [
                self.records[record_id]["metadata"] for record_id in selected
            ]
        return result

    def count(self):
        return len(self.records)

    def modify(self, metadata=None, **kwargs):
        if metadata is not None:
            self.metadata = dict(metadata)


class FakeClient:
    def __init__(self, missing=False):
        self.collection = FakeCollection()
        self.deleted = None
        self.created_metadata = None
        self.missing = missing

    def delete_collection(self, name):
        if self.missing:
            import chromadb

            raise chromadb.errors.NotFoundError("no such collection")
        self.deleted = name
        self.collection.records.clear()
        # Keep batches as an operation history across collection replacement;
        # records remain the source of truth for the collection's current rows.

    def get_or_create_collection(self, name, metadata):
        self.created_metadata = metadata
        if not self.collection.records:
            self.collection.metadata = dict(metadata)
        return self.collection

    def get_collection(self, name):
        return self.collection


def _write_json(tmp_path, n=3):
    # Shaped like `refined.json`: the display pair plus the converged pair.
    data = [
        _refined(
            f"Judul {i}",
            "abstrak",
            creators=["A", "B"],
            url=f"http://x/{i}.pdf",
            date="2024",
            oai_identifier=f"oai:test:{i}",
            oai_datestamp="2026-11-28",
        )
        for i in range(n)
    ]
    json_path = tmp_path / "refined.json"
    json_path.write_text(json.dumps(data), encoding="utf-8")
    return json_path


def test_build_index_creates_cosine_collection_and_deletes_old_one(tmp_path):
    json_path = _write_json(tmp_path)

    client = FakeClient()
    total = build.build_index(
        json_path=json_path, batch_size=2, model=FakeModel(), client=client, backup=False
    )

    assert total == 3
    assert client.deleted == ingestion_settings.SETTINGS.collection_name
    assert client.created_metadata["hnsw:space"] == "cosine"


def test_build_index_records_model_id_scheme_and_corpus_hash(tmp_path):
    json_path = _write_json(tmp_path)

    client = FakeClient()
    build.build_index(
        json_path=json_path, batch_size=2, model=FakeModel(), client=client, backup=False
    )

    assert client.created_metadata["embedding_model"] == ingestion_settings.SETTINGS.model_name
    assert client.created_metadata["id_scheme"] == ids.INDEX_ID_SCHEME
    assert client.created_metadata["corpus_hash"]


def test_build_index_inserts_in_batches_of_configured_size(tmp_path):
    json_path = _write_json(tmp_path)

    client = FakeClient()
    build.build_index(
        json_path=json_path, batch_size=2, model=FakeModel(), client=client, backup=False
    )

    assert [len(b["ids"]) for b in client.collection.batches] == [2, 1]
    assert client.collection.batches[0]["metadatas"][0]["creators"] == "A, B"
    assert client.collection.batches[0]["documents"][0] == "Judul 0. abstrak"


def test_build_index_tolerates_missing_collection(tmp_path):
    # First build: deleting a collection that does not exist is not an error.
    client = FakeClient(missing=True)
    assert build.build_index(
        json_path=_write_json(tmp_path), model=FakeModel(), client=client, backup=False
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
        build.build_index(json_path=json_path, model=FakeModel(), client=FakeClient(), backup=False)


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


def test_build_index_names_a_missing_corpus(tmp_path):
    missing_path = tmp_path / "never-created.json"
    with pytest.raises(ValueError) as excinfo:
        build.build_index(
            json_path=missing_path, model=FakeModel(), client=FakeClient(), backup=False
        )

    message = str(excinfo.value)
    assert str(missing_path) in message
    assert "--harvest first" in message


class CountingCollection(FakeCollection):
    """A fake collection that supports the resume and incremental read paths."""


class CountingClient(FakeClient):
    def __init__(self, collection=None, fail_after=None, refuse_delete=False):
        super().__init__()
        self.collection = collection or CountingCollection()
        self.fail_after = fail_after
        self.refuse_delete = refuse_delete

    def delete_collection(self, name):
        if self.refuse_delete:
            raise AssertionError("a resume must not delete the collection")
        super().delete_collection(name)

    def get_or_create_collection(self, name, metadata):
        self.created_metadata = metadata
        collection = self.collection
        if not collection.records:
            collection.metadata = dict(metadata)
        client = self
        fail_after = client.fail_after

        class Guarded:
            metadata = collection.metadata

            def add(self, ids, embeddings, metadatas, documents):
                added = collection.count()
                if fail_after is not None:
                    remaining = fail_after - added
                    if remaining <= 0:
                        raise KeyboardInterrupt("killed mid-insert")
                    if remaining < len(ids):
                        collection.add(
                            ids=ids[:remaining],
                            embeddings=embeddings[:remaining],
                            metadatas=metadatas[:remaining],
                            documents=documents[:remaining],
                        )
                        raise KeyboardInterrupt("killed mid-insert")
                collection.add(
                    ids=ids,
                    embeddings=embeddings,
                    metadatas=metadatas,
                    documents=documents,
                )

            def count(self):
                return collection.count()

            def get(self, ids=None, include=None):
                return collection.get(ids=ids, include=include)

            def upsert(self, ids, embeddings, metadatas, documents):
                collection.upsert(
                    ids=ids,
                    embeddings=embeddings,
                    metadatas=metadatas,
                    documents=documents,
                )

            def update(self, ids, metadatas):
                collection.update(ids=ids, metadatas=metadatas)

            def delete(self, ids):
                collection.delete(ids=ids)

        return Guarded()


def test_index_crash_leaves_a_resumable_partial_collection(tmp_path):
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
    assert first.deleted == ingestion_settings.SETTINGS.collection_name
    assert first.collection.count() == 2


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


def test_index_resume_after_an_insert_kill_reuses_the_complete_cache(tmp_path):
    # A kill during inserting leaves a *finished* encode cache behind. The
    # resume must use it: re-encoding 48k abstracts because the insert was
    # interrupted would be the most expensive possible way to recover.
    json_path = _write_json(tmp_path, n=4)
    temp = tmp_path / "temp"

    with pytest.raises(KeyboardInterrupt):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=CountingClient(fail_after=2),
            embed_chunk_size=2,
            temp_dir=temp, backup=False
    )
    state = json.loads((temp / "index_state.json").read_text(encoding="utf-8"))
    assert state["phase"] == "building"
    assert (temp / "index_vectors.npy").exists()

    model = CountingModel()
    build.build_index(
        json_path=json_path,
        model=model,
        client=CountingClient(),
        embed_chunk_size=2,
        temp_dir=temp, backup=False
    )

    # Nothing was encoded again; the whole cache was reused.
    assert model.calls == []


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


def test_record_id_requires_a_stable_identity():
    with pytest.raises(ValueError, match="no OAI identifier or document URL"):
        ids._record_id({})

    oai_id = ids._record_id({"oai_identifier": "oai:test:1"})
    url_id = ids._record_id({"url": "https://example.org/paper.pdf"})
    assert oai_id != url_id
    assert oai_id == ids._record_id(
        {"oai_identifier": "oai:test:1", "url": "https://example.org/other.pdf"}
    )


def test_build_index_rejects_records_without_stable_identity(tmp_path):
    json_path = tmp_path / "refined.json"
    json_path.write_text(
        json.dumps([_refined("No identity", "abstract", creators=[], url="", date="2024")]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="no OAI identifier or document URL"):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=FakeClient(), backup=False
        )


def test_build_index_uses_stable_oai_ids(tmp_path):
    json_path = _write_json(tmp_path, n=2)
    client = FakeClient()
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    stored = list(client.collection.records)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert stored == [
        ids._record_id(item) for item in data
    ]
    assert all(record_id.startswith("record_") for record_id in stored)
    assert (
        client.collection.records[stored[0]]["metadata"]["oai_identifier"]
        == "oai:test:0"
    )


class CountingModel(FakeModel):
    def __init__(self):
        self.calls = []

    def encode(self, documents, batch_size=64, show_progress_bar=False):
        self.calls.append(list(documents))
        return FakeEmbeddings([[1.0, 0.0] for _ in documents])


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
# ---------- query demo ----------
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


def _build_finished_collection(tmp_path, n=3):
    """A finished build: refined.json in tmp_path plus the client that built it."""
    json_path = _write_json(tmp_path, n=n)
    first = CountingClient()
    build.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=first,
        batch_size=2,
        temp_dir=tmp_path / "temp", backup=False
    )
    return first


def _completed(tmp_path, n=3, mutate=None):
    """A finished build: its JSON, its collection, and a client reopened on it."""
    first = _build_finished_collection(tmp_path, n=n)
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


def test_unchanged_corpus_does_not_encode_or_insert(tmp_path):
    first = _build_finished_collection(tmp_path, n=3)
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


def test_up_to_date_logs_one_line(tmp_path, caplog):
    first = _build_finished_collection(tmp_path, n=3)
    json_path = tmp_path / "refined.json"
    client = ReopenClient(collection=first.collection)

    with caplog.at_level("INFO"):
        build.build_index(
            json_path=json_path, model=CountingModel(), client=client, backup=False
    )

    assert "index up to date" in caplog.text


def test_different_hash_rebuilds_the_collection(tmp_path):
    json_path, collection, client = _completed(tmp_path, n=3)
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


def test_matching_hash_with_wrong_count_rebuilds(tmp_path):
    # The metadata says this corpus, but rows are missing: not the fast path.
    json_path, collection, client = _completed(tmp_path, n=4)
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


def test_missing_corpus_hash_falls_through(tmp_path):
    # Legacy collections predate `corpus_hash`; they rebuild, not crash.
    def drop_hash(collection):
        collection.metadata.pop("corpus_hash")

    json_path, _, client = _completed(tmp_path, n=3, mutate=drop_hash)
    build.build_index(json_path=json_path, model=FakeModel(), client=client, backup=False)

    assert client.deleted == ingestion_settings.SETTINGS.collection_name


def test_collection_without_metadata_falls_through(tmp_path):
    # A collection created without any metadata has `.metadata is None`; reading
    # it as a dict must not raise, and must not be mistaken for a match.
    json_path, collection, client = _completed(tmp_path, n=3)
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


def test_up_to_date_clears_leftover_resume_state(tmp_path):
    # A crash while writing the marker can leave resume state behind even though
    # the collection already matches: the fast path must not keep it.
    json_path, _, client = _completed(tmp_path, n=3)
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


def test_fingerprint_ignores_metadata_that_is_not_embedded(tmp_path):
    # The whole point of hashing text rather than file bytes: `creators`,
    # `date` and `url` do not reach the model, so they must not invalidate it.
    base = [
        _refined(
            "Judul",
            "abstrak",
            creators=["A"],
            url="http://x/1.pdf",
            date="2024",
        )
    ]
    other = [dict(base[0], creators=["B", "C"], date="1999", url="http://y/2.pdf")]

    def texts(records):
        return [ids._index_payload(r)[0] for r in records]

    assert ids._corpus_fingerprint(texts(base)) == ids._corpus_fingerprint(
        texts(other)
    )


def test_fingerprint_tracks_order_and_separators():
    # Two strings that would concatenate to the same bytes must not collide.
    assert ids._corpus_fingerprint(["ab", "c"]) != ids._corpus_fingerprint(
        ["a", "bc"]
    )
    assert ids._corpus_fingerprint(["a", "b"]) != ids._corpus_fingerprint(
        ["b", "a"]
    )


# ---------- device selection ----------
def test_up_to_date_does_not_resolve_a_device(tmp_path, monkeypatch):
    # The fast path must stay torch-free: resolving the device imports torch,
    # and a rerun over an unchanged corpus should not pay even that.
    json_path, _, client = _completed(tmp_path, n=3)

    def explode(*args, **kwargs):
        raise AssertionError("the up-to-date path must not resolve a device")

    monkeypatch.setattr(chroma, "resolve_device", explode)

    assert build.build_index(json_path=json_path, client=client, backup=False) == 3


def test_build_index_loads_the_model_on_the_resolved_device(tmp_path, monkeypatch):
    json_path = _write_json(tmp_path)
    recorded = {}

    class RecordingTransformer:
        def __init__(self, name, device=None):
            recorded["name"] = name
            recorded["device"] = device

        def encode(self, documents, batch_size=64, show_progress_bar=False):
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    monkeypatch.setattr(chroma, "resolve_device", lambda *a, **k: "cuda")
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=RecordingTransformer),
    )

    stats = {}
    total = build.build_index(
        json_path=json_path,
        client=CountingClient(),
        temp_dir=tmp_path / "temp",
        stats=stats, backup=False
    )

    assert total == 3
    assert recorded["device"] == "cuda"
    assert stats["device"] == "cuda"


def test_build_index_records_the_device_that_created_the_collection(
    tmp_path, monkeypatch
):
    json_path = _write_json(tmp_path)

    class RecordingTransformer:
        def __init__(self, name, device=None):
            pass

        def encode(self, documents, batch_size=64, show_progress_bar=False):
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    monkeypatch.setattr(chroma, "resolve_device", lambda *a, **k: "cuda")
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=RecordingTransformer),
    )

    client = CountingClient()
    build.build_index(
        json_path=json_path, client=client, temp_dir=tmp_path / "temp", backup=False
    )

    assert client.created_metadata["build_device"] == "cuda"


def test_build_index_logs_the_model_window(tmp_path, monkeypatch, caplog):
    json_path = _write_json(tmp_path)

    class WindowTransformer:
        def __init__(self, name, device=None):
            self.max_seq_length = 128

        class _AutoModel:
            class _Config:
                max_position_embeddings = 514

            config = _Config()

        auto_model = _AutoModel()

        def __getitem__(self, index):
            return self

        def encode(self, documents, batch_size=64, show_progress_bar=False):
            return FakeEmbeddings([[1.0, 0.0] for _ in documents])

    monkeypatch.setattr(chroma, "resolve_device", lambda *a, **k: "cpu")
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(SentenceTransformer=WindowTransformer),
    )

    with caplog.at_level("INFO"):
        build.build_index(
            json_path=json_path, client=CountingClient(), temp_dir=tmp_path / "temp", backup=False
        )

    record = next(
        r for r in caplog.records if r.getMessage() == "embedding device"
    )
    assert record.extra_data["max_seq_length"] == 128
    assert record.extra_data["max_position_embeddings"] == 514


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


def test_corrupt_index_state_is_reported_and_ignored(tmp_path, caplog):
    # A missing state file is the normal first build; a corrupt one used to look
    # identical and silently fall into _resumable_stored_ids, which deletes the
    # collection. It still returns None, but now it says so.
    state_file = tmp_path / "index_state.json"
    state_file.write_text("{", encoding="utf-8")

    with caplog.at_level("WARNING"):
        assert state._load_index_state(state_file) is None

    warnings = [
        r for r in caplog.records if r.getMessage() == "index resume state unreadable"
    ]
    assert len(warnings) == 1
    assert warnings[0].extra_data["path"] == state_file

    caplog.clear()
    with caplog.at_level("WARNING"):
        assert state._load_index_state(tmp_path / "absent.json") is None
    assert caplog.records == []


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


# ---- normalized text, filter_version, deletion, mass-delete guard ----------
class RecordingModel(FakeModel):
    """Records every text it is asked to embed, so the tests can read the input."""

    def __init__(self):
        self.seen: list[str] = []

    def encode(self, documents, batch_size=64, show_progress_bar=False):
        self.seen.extend(documents)
        return super().encode(documents, batch_size, show_progress_bar)


def _filtered_collection(client, filter_version_value):
    """Give the fake collection the metadata `build_index` would have written."""
    client.collection.metadata = {
        "hnsw:space": "cosine",
        "embedding_model": ingestion_settings.SETTINGS.model_name,
        "id_scheme": ids.INDEX_ID_SCHEME,
        "corpus_hash": "irrelevant",
        "filter_version": filter_version_value,
    }


def test_index_payload_joins_dublin_core_like_creators():
    # Chroma metadata values must be scalars; the five stage-3 lists are joined
    # with the same ", " `creators` already uses, never stored as lists.
    item = _refined(
        "Judul",
        "Abstrak",
        dc_type=["Article"],
        dc_subject=["Teknik", "Air"],
        dc_language=["id"],
        dc_publisher=["Undip"],
        sets=["undip:article"],
    )
    _, metadata = ids._index_payload(item)
    assert metadata["dc_type"] == "Article"
    assert metadata["dc_subject"] == "Teknik, Air"
    assert metadata["dc_language"] == "id"
    assert metadata["dc_publisher"] == "Undip"
    assert metadata["sets"] == "undip:article"


def test_index_payload_absent_dublin_core_becomes_empty_strings():
    _, metadata = ids._index_payload(_refined("Judul", "Abstrak"))
    for key in ("dc_type", "dc_subject", "dc_language", "dc_publisher", "sets"):
        assert metadata[key] == ""


def test_dublin_core_metadata_changes_record_hash_not_content_hash():
    # Metadata-only: the five fields must move `record_hash` (so --upsert
    # refreshes the row) and leave `content_hash` alone (so nothing re-embeds).
    bare = _refined("Judul", "Abstrak")
    enriched = _refined(
        "Judul",
        "Abstrak",
        dc_type=["Article"],
        dc_subject=["Teknik"],
        dc_language=["id"],
        dc_publisher=["Undip"],
        sets=["undip:article"],
    )
    document_a, before = ids._index_payload(bare)
    document_b, after = ids._index_payload(enriched)
    assert document_a == document_b
    assert before["content_hash"] == after["content_hash"]
    assert before["record_hash"] != after["record_hash"]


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


def test_index_payload_embeds_the_normalized_pair(tmp_path):
    # The separator is the one production already used for
    # `"{title}. {description}"` -- ". " -- and the normalized pair replaces the
    # original pair in the embedded text only.
    item = _refined(
        "Judul Asli",
        "Abstrak asli.",
        title_normalized="judul asli",
        description_normalized="abstrak bersih",
    )
    document, metadata = ids._index_payload(item)
    assert document == "judul asli. abstrak bersih"
    assert ". " in document
    # Display and citation keep the source text.
    assert metadata["title"] == "Judul Asli"
    assert metadata["description"] == "Abstrak asli."


def test_index_payload_requires_the_normalized_title():
    # No fallback: a missing `title_normalized` means the corpus is malformed,
    # and embedding the original title would be the very bug this stage fixes.
    item = _refined("Judul Asli", "Abstrak asli.", oai_identifier="oai:test:missing")
    del item["title_normalized"]
    with pytest.raises(ValueError) as caught:
        ids._index_payload(item)
    message = str(caught.value)
    assert "title_normalized" in message
    assert "oai:test:missing" in message
    assert "--filter" in message


def test_index_payload_requires_the_normalized_description():
    item = _refined("Judul Asli", "Abstrak asli.", oai_identifier="oai:test:missing")
    del item["description_normalized"]
    with pytest.raises(ValueError) as caught:
        ids._index_payload(item)
    message = str(caught.value)
    assert "description_normalized" in message
    assert "oai:test:missing" in message


def test_build_index_fails_loudly_on_a_corpus_without_normalized_fields(tmp_path):
    # The error must reach the caller, not be swallowed into a silent embed.
    json_path = tmp_path / "refined.json"
    item = _refined(
        "Judul Asli",
        "Abstrak asli.",
        url="http://x/1.pdf",
        date="2024",
        oai_identifier="oai:test:malformed",
    )
    del item["title_normalized"]
    json_path.write_text(json.dumps([item]), encoding="utf-8")

    with pytest.raises(ValueError, match="oai:test:malformed"):
        build.build_index(
            json_path=json_path,
            model=FakeModel(),
            client=FakeClient(),
            backup=False,
        )


def test_build_index_feeds_the_encoder_the_normalized_text(tmp_path):
    json_path = tmp_path / "refined.json"
    json_path.write_text(json.dumps([_refined(
        "Judul Asli",
        "Abstrak asli.",
        title_normalized="judul asli",
        description_normalized="abstrak bersih",
        url="http://x/1.pdf",
        creators=["A"],
        date="2024",
    )]), encoding="utf-8")

    model = RecordingModel()
    client = FakeClient()
    build.build_index(
        json_path=json_path, model=model, client=client, backup=False
    )

    assert model.seen == ["judul asli. abstrak bersih"]
    stored = next(iter(client.collection.records.values()))
    assert stored["metadata"]["title"] == "Judul Asli"
    assert stored["metadata"]["description"] == "Abstrak asli."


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


def test_backup_copies_and_verifies_the_database(tmp_path):
    db = tmp_path / "vector_db"
    db.mkdir()
    (db / "chroma.sqlite3").write_bytes(b"x" * 128)
    (db / "segment").mkdir()
    (db / "segment" / "data.bin").write_bytes(b"y" * 64)

    target = backup_module._backup_before_build(db)

    assert target is not None
    assert target.parent.name == "backups"
    assert (target / "chroma.sqlite3").read_bytes() == b"x" * 128
    assert (target / "segment" / "data.bin").read_bytes() == b"y" * 64
    # The original is untouched: a copy, not a move.
    assert db.is_dir()


def test_backup_refuses_when_free_space_is_short(tmp_path, monkeypatch):
    db = tmp_path / "vector_db"
    db.mkdir()
    (db / "chroma.sqlite3").write_bytes(b"x" * 1024)

    monkeypatch.setattr(
        backup_module.shutil, "disk_usage",
        lambda path: type("U", (), {"free": 0, "total": 1, "used": 1})(),
    )
    with pytest.raises(ValueError, match="free disk space"):
        backup_module._backup_before_build(db)
    assert not (tmp_path / "backups").exists()


def test_backup_verification_catches_a_short_copy(tmp_path):
    source = tmp_path / "a"
    backup_dir = tmp_path / "b"
    source.mkdir()
    backup_dir.mkdir()
    (source / "one").write_bytes(b"1" * 10)
    (backup_dir / "one").write_bytes(b"1" * 5)

    with pytest.raises(ValueError, match="failed verification"):
        backup_module._verify_backup(source, backup_dir)
