"""Fakes shared by the `ingestion/index/` tests."""

import json

from ingestion.filter.version import filter_version
from ingestion.support import settings as ingestion_settings
from ingestion.index import ids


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


class CountingModel(FakeModel):
    def __init__(self):
        self.calls = []

    def encode(self, documents, batch_size=64, show_progress_bar=False):
        self.calls.append(list(documents))
        return FakeEmbeddings([[1.0, 0.0] for _ in documents])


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
        "embed_max_seq_length": ingestion_settings.SETTINGS.embed_max_seq_length,
    }
