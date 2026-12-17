"""Tests for the `ingestion.cli` main integration with the index."""

import json
import sys
import types
from contextlib import nullcontext
from pathlib import Path

from ingestion.cli import main as ingest
from ingestion.index import build, chroma, ids
from ingestion.support import paths
from tests.support.filter_fixtures import normalized_record, write_normalized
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


def harvested_line(
    *, identifier="oai:1", title="Judul", description="", creators=None,
    date=None, urls=None, relations=None, receipt_index=0, datestamp="2026-11-28",
    dc_type=None, dc_subject=None, dc_language=None, dc_publisher=None, sets=None,
):
    """One `harvested.jsonl` line, the shape stage 1 writes."""
    dc = {
        "title": [title] if title is not None else [],
        "creator": list(creators or []),
        "description": [description] if description is not None else [],
        "date": [date] if date is not None else [],
        "identifier": list(urls if urls is not None else ["https://example.org/1.pdf"]),
        "relation": list(relations or []),
        "type": list(dc_type or []),
        "subject": list(dc_subject or []),
        "language": list(dc_language or []),
        "publisher": list(dc_publisher or []),
    }
    return {
        "oai_identifier": identifier,
        "oai_datestamp": datestamp,
        "deleted": False,
        "sets": list(sets or []),
        "receipt_index": receipt_index,
        "page_sha256": "",
        "dc_sha256": "",
        "dc": dc,
    }


def write_harvested(temp_dir, records):
    path = paths.pipeline_paths(temp_dir).harvested
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return path


# ---------- CLI -------------------------------------------------------------
def test_cli_normalize_flag_runs_the_stage(tmp_path, ingest_settings, monkeypatch):
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(tmp_path, [harvested_line(identifier="oai:1")])
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--normalize", "--limit", "1"]) == 0
    assert paths.pipeline_paths(tmp_path).normalized.exists()


def test_cli_limit_writes_no_manifest(tmp_path, ingest_settings, monkeypatch):
    ingest_settings(temp_dir=str(tmp_path))
    write_harvested(
        tmp_path, [harvested_line(identifier=f"oai:{i}") for i in range(4)]
    )
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--normalize", "--limit", "2"]) == 0
    normalized = paths.pipeline_paths(tmp_path).normalized
    assert len(normalized.read_text(encoding="utf-8").splitlines()) == 2
    # A truncated artifact must not carry a whole-corpus manifest.
    assert not paths.pipeline_paths(tmp_path).normalize_manifest.exists()


def test_cli_filter_flag_runs_the_stage(tmp_path, ingest_settings, monkeypatch):
    ingest_settings(temp_dir=str(tmp_path))
    write_normalized(tmp_path, [normalized_record()])
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--filter"]) == 0
    assert paths.pipeline_paths(tmp_path).filtered.exists()
    assert paths.pipeline_paths(tmp_path).refined.exists()
