"""Tests for the `ingestion.cli` main integration with the index."""

import json
import sys
import types
from contextlib import nullcontext

from ingestion.cli import main as ingest
from ingestion.index import build, chroma, ids
from tests.support.index_fakes import (
    FakeClient,
    FakeEmbeddings,
    FakeModel,
    _write_json,
)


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
