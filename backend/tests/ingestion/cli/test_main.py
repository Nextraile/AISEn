"""Tests for the `ingestion.cli` main integration with the index."""

import ast
import json
import sys
import types
from contextlib import nullcontext
from pathlib import Path

import pytest

from common.log import EVENT_NAMES, RunIdFilter
from ingestion import reporting
from ingestion.cli import main as ingest
from ingestion.index import build, chroma, ids
from ingestion.support import paths
from ingestion.support import settings as ingestion_settings
from tests.support.filter_fixtures import normalized_record, write_normalized
from tests.support.subprocess_env import run_python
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
        def __init__(self, name, device=None, **kwargs):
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


def test_index_run_records_the_embed_dtype_and_model_window(
    tmp_path, monkeypatch, ingest_settings
):
    from common.model_loader import LoadedModel

    _, data_dir = _index_settings(tmp_path, monkeypatch, FakeClient(), ingest_settings)
    monkeypatch.setattr(
        chroma,
        "load_embedding_model",
        lambda *args, **kwargs: LoadedModel(
            model=FakeModel(), device="cpu", dtype="float32", window=(128, 514)
        ),
    )

    assert ingest.main(["--index"]) == 0

    entry = json.loads(
        (data_dir / "temp" / "history.json").read_text(encoding="utf-8")
    )
    assert entry["embed_dtype"] == "float32"
    assert entry["model_window"] == [128, 514]


def test_upsert_run_records_the_embed_dtype_and_model_window(
    tmp_path, monkeypatch, ingest_settings
):
    from common.model_loader import LoadedModel

    client = FakeClient()
    json_path, data_dir = _index_settings(
        tmp_path, monkeypatch, client, ingest_settings, n=1
    )
    build.build_index(
        json_path=json_path,
        model=FakeModel(),
        client=client,
        temp_dir=str(data_dir / "temp"),
        backup=False,
    )
    items = json.loads(json_path.read_text(encoding="utf-8"))
    items[0]["description_normalized"] = "abstrak yang telah diperbarui"
    json_path.write_text(json.dumps(items), encoding="utf-8")

    monkeypatch.setattr(
        chroma,
        "load_embedding_model",
        lambda *args, **kwargs: LoadedModel(
            model=FakeModel(), device="cpu", dtype="float32", window=(128, 514)
        ),
    )
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())

    assert ingest.main(["--upsert"]) == 0

    entry = json.loads(
        (data_dir / "temp" / "history.json").read_text(encoding="utf-8")
    )
    assert entry["embed_dtype"] == "float32"
    assert entry["model_window"] == [128, 514]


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


def test_harvest_skipped_count_reaches_the_run_summary(tmp_path, monkeypatch, ingest_settings):
    data_dir = tmp_path / "data"
    ingest_settings(
        ingest_json_path=str(data_dir / "d.json"),
        temp_dir=str(data_dir / "temp"),
    )

    def fake_harvest(**kwargs):
        kwargs["stats"].update({"scanned": 900, "skipped": 3})
        return [{"title": "A"}]

    monkeypatch.setattr(ingest, "harvest", fake_harvest)

    assert ingest.main(["--harvest", "--fresh"]) == 0

    entry = json.loads((data_dir / "temp" / "history.json").read_text(encoding="utf-8"))
    assert entry["records_skipped"] == 3
    assert entry["records_harvested"] == 1

@pytest.mark.parametrize(
    "extra_args",
    [
        ["--query", "example"],
        ["--index"],
        ["--harvest"],
        ["--upsert"],
        ["--all"],
    ],
)
def test_main_sync_rejects_other_operation_flags(monkeypatch, extra_args):
    monkeypatch.setattr(
        ingest,
        "ingest_lock",
        lambda: pytest.fail("--sync flag conflicts must be rejected before locking"),
    )

    with pytest.raises(SystemExit) as exc_info:
        ingest.main(["--sync", *extra_args])

    assert exc_info.value.code == 2


@pytest.mark.parametrize("override", ["--json", "--db"])
def test_main_sync_refuses_per_run_corpus_or_database_overrides(
    tmp_path, monkeypatch, override, ingest_settings
):
    data_dir = tmp_path / "configured"
    settings = ingest_settings(
        ingest_json_path=str(data_dir / "documents.json"),
        db_path=str(data_dir / "vector_db"),
        temp_dir=str(data_dir / "temp"),
    )

    lock_calls = []
    monkeypatch.setattr(
        ingest,
        "ingest_lock",
        lambda: lock_calls.append("lock") or nullcontext(),
    )
    monkeypatch.setattr(
        ingest,
        "incremental_harvest",
        lambda **kwargs: pytest.fail("sync must be rejected before harvesting"),
    )

    alternate = tmp_path / (
        "alternate.json" if override == "--json" else "alternate_db"
    )
    assert ingest.main(["--sync", override, str(alternate)]) == 1
    assert lock_calls == []


def test_main_all_resets_incremental_sync_state_after_harvest_and_index(
    tmp_path, monkeypatch, ingest_settings
):
    data_dir = tmp_path / "data"
    temp_dir = data_dir / "temp"
    settings = ingest_settings(
        ingest_json_path=str(data_dir / "documents.json"),
        temp_dir=str(temp_dir),
    )
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())

    state_path = paths.sync_state_path()
    pending_path = paths.sync_pending_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"last_until": "2026-11-29"}), encoding="utf-8")
    pending_path.write_text(json.dumps({"changes": []}), encoding="utf-8")

    events = []

    def fake_harvest(**kwargs):
        events.append("harvest")
        kwargs["stats"].update({"skipped": 0})
        return [{"title": "Fresh baseline"}]

    def fake_build_index(**kwargs):
        events.append("index")
        return 1

    monkeypatch.setattr(ingest, "harvest", fake_harvest)
    monkeypatch.setattr(ingest, "build_index", fake_build_index)
    monkeypatch.setattr(ingest, "filter_records", lambda *args, **kwargs: {
        "scanned": 0, "kept": 0, "dropped": {}, "dropped_total": 0,
        "filter_version": "test", "input_sha256": None,
    })
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--all"]) == 0

    # `--all` runs the whole pipeline in stage order: harvest, normalize,
    # filter, index. The normalize stage finds no harvested artifact here and
    # writes nothing, and filter writes no `refined.json`, but `index` is still
    # reached -- that is the commit's point: `--all` now ends at stage 4.
    assert events == ["harvest", "index"]
    assert not state_path.exists()
    assert not pending_path.exists()


def test_main_sync_commits_checkpoint_after_chroma_changes(tmp_path, monkeypatch, caplog):
    events = []

    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    monkeypatch.setattr(
        ingest,
        "incremental_harvest",
        lambda **kwargs: (
            events.append("harvest")
            or {
                "deleted_identifiers": ["oai:test:deleted"],
                "records_seen": 1,
                "records_added": 0,
                "records_removed": 1,
                "tombstones": 1,
                "invalid": 0,
                "skipped": 3,
                "from": "2026-11-27",
                "until": "2026-11-29",
            }
        ),
    )

    def fake_upsert(**kwargs):
        events.append("upsert")
        kwargs["stats"].update({
            "updated": 0,
            "reembedded": 0,
            "metadata_updated": 0,
            "unchanged": 2,
            "documents": 2,
        })

    def fake_delete(identifiers, **kwargs):
        events.append(("delete", identifiers))
        return 1

    monkeypatch.setattr(ingest, "upsert_index", fake_upsert)
    monkeypatch.setattr(ingest, "delete_index_records", fake_delete)
    run_summary = {}
    monkeypatch.setattr(
        ingest, "_write_run_summary", lambda **kwargs: run_summary.update(kwargs)
    )

    with caplog.at_level("INFO"):
        assert ingest.main(["--sync"]) == 0
    assert events[0:3] == [
        "harvest",
        "upsert",
        ("delete", ["oai:test:deleted"]),
    ]
    # Proves absence, not non-regression: the legacy checkpoint is never written.
    assert not paths.sync_state_path().exists()
    assert run_summary["counts"]["skipped"] == 3
    sync_complete = next(
        record for record in caplog.records
        if record.getMessage() == "stage complete"
        and record.extra_data.get("stage") == "sync"
    )
    assert sync_complete.extra_data["skipped"] == 3


def test_failed_run_does_not_touch_history(tmp_path, monkeypatch, caplog):
    # The incident this guards: a traceback scrolls past and a --rm container
    # takes the only copy with it, so nothing says the run failed.
    import dataclasses

    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(tmp_path / "d.json"),
            temp_dir=str(tmp_path),
        ),
    )

    class LockThatChecksFailureMarker:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            if exc_type is not None:
                marker = json.loads(
                    (tmp_path / "ingest_in_progress.json").read_text(
                        encoding="utf-8"
                    )
                )
                assert marker["status"] == "failed"
            return False

    monkeypatch.setattr(
        ingest, "ingest_lock", lambda: LockThatChecksFailureMarker()
    )

    def boom(**kwargs):
        raise TypeError("sequence item 1: expected str instance, NoneType found")

    monkeypatch.setattr(ingest, "harvest", boom)

    with caplog.at_level("ERROR"):
        code = ingest.main(["--harvest"])

    assert code == 1
    # The rendered line is `[time] [ERROR] [ingest]: INGEST FAILED | stage=...`.
    # `caplog.text` goes through pytest's own handler, so assert on the record's
    # data rather than the formatted string, which is the formatter's business.
    failed = [r for r in caplog.records if r.getMessage() == "INGEST FAILED"]
    assert failed, caplog.text
    assert failed[0].extra_data["stage"] == "harvest"
    assert failed[0].extra_data["error"].startswith("TypeError: sequence item 1")

    # A failure must not be appended: /ready reads the last line as the state of
    # the data, and a failed run produced none.
    assert not (tmp_path / "history.json").exists()
    run_marker = json.loads(
        (tmp_path / "ingest_in_progress.json").read_text(encoding="utf-8")
    )
    assert run_marker["status"] == "failed"
    assert run_marker["run_id"]
    assert run_marker["stage"] == "harvest"
    assert run_marker["error"].startswith("TypeError: sequence item 1")

def test_successful_run_records_what_it_resumed_from(
    tmp_path, monkeypatch, ingest_settings
):
    data_dir = tmp_path / "data"
    ingest_settings(
        ingest_json_path=str(data_dir / "d.json"),
        temp_dir=str(data_dir / "temp"),
    )
    journal = data_dir / "temp" / "harvested.jsonl"
    journal.parent.mkdir(parents=True)
    journal.write_text('{"title": "Lama"}\n{"title": "Lama 2"}\n', encoding="utf-8")
    (data_dir / "temp" / "harvest_state.json").write_text(
        json.dumps({"next_token": "offset%3D100", "scanned": 812, "valid": 2}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        ingest,
        "harvest",
        lambda **kwargs: [{"title": "Lama"}, {"title": "Lama 2"}, {"title": "Baru"}],
    )

    assert ingest.main(["--harvest"]) == 0

    entry = json.loads((data_dir / "temp" / "history.json").read_text(encoding="utf-8"))
    assert entry["records_harvested"] == 3
    assert entry["resume_from"] == {"records": 2, "scanned": 812}


def test_fresh_run_records_no_resume_state(tmp_path, monkeypatch):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(data_dir / "d.json"),
            temp_dir=str(data_dir / "temp"),
        ),
    )
    monkeypatch.setattr(ingest, "harvest", lambda **kwargs: [{"title": "A"}])

    assert ingest.main(["--harvest", "--fresh"]) == 0

    entry = json.loads((data_dir / "temp" / "history.json").read_text(encoding="utf-8"))
    assert entry["resume_from"] is None
    assert not (data_dir / "temp" / "ingest_in_progress.json").exists()

def test_failed_history_write_still_exits_zero(
    tmp_path, monkeypatch, caplog, ingest_settings
):
    # The corpus already advanced by the time the summary is written, so a
    # read-only mount or a full disk must not turn a finished run into a failure.
    data_dir = tmp_path / "data"
    ingest_settings(
        ingest_json_path=str(data_dir / "d.json"),
        temp_dir=str(data_dir / "temp"),
    )
    monkeypatch.setattr(ingest, "harvest", lambda **kwargs: [{"title": "A"}])

    def full_disk(**kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(ingest, "_write_run_summary", full_disk)

    finished = []
    real_finish_run = reporting.finish_run

    def spy_finish_run():
        finished.append(True)
        real_finish_run()

    monkeypatch.setattr(ingest, "finish_run", spy_finish_run)

    with caplog.at_level("INFO"):
        code = ingest.main(["--harvest"])

    assert code == 0
    failed = [r for r in caplog.records if r.getMessage() == "ingest history write failed"]
    assert len(failed) == 1, caplog.text
    assert failed[0].levelname == "ERROR"
    assert "disk full" in failed[0].extra_data["error"]
    complete = [r for r in caplog.records if r.getMessage() == "ingest complete"]
    assert complete, caplog.text
    # finish_run() must still clear the in-progress marker even though the
    # history write raised; an early return would leak the marker and make the
    # next run warn about an interrupted run that actually completed.
    assert finished == [True]
    assert not (data_dir / "temp" / "ingest_in_progress.json").exists()


# Event names used by application call sites must belong to the shared registry.
def test_application_event_literals_are_registered():
    backend_root = Path(__file__).resolve().parents[1]
    unregistered: list[tuple[str, str]] = []

    def string_literals(node: ast.AST) -> set[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, (ast.Dict, ast.List, ast.Tuple, ast.Set)):
            values: set[str] = set()
            for child in ast.iter_child_nodes(node):
                values.update(string_literals(child))
            return values
        if isinstance(node, ast.IfExp):
            return string_literals(node.body) | string_literals(node.orelse)
        return set()

    for source_path in backend_root.rglob("*.py"):
        if "__pycache__" in source_path.parts:
            continue
        try:
            tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "event":
                    for event in string_literals(value):
                        if event not in EVENT_NAMES:
                            unregistered.append((str(source_path.relative_to(backend_root)), event))

    assert unregistered == []


def test_main_reports_stage_local_durations_separately_from_run(tmp_path, monkeypatch, caplog):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(data_dir / "documents.json"),
            temp_dir=str(data_dir / "temp"),
        ),
    )
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    monkeypatch.setattr(ingest, "reset_incremental_sync_state", lambda: None)

    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def advance(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(ingest.time, "monotonic", clock.monotonic)

    def fake_harvest(**kwargs):
        clock.advance(2.0)
        kwargs["stats"].update({
            "scanned": 3, "kept": 2, "dropped": {"unsuitable": 1},
            "dropped_total": 1, "skipped": 0,
        })
        return [{"title": "A"}, {"title": "B"}]

    def fake_index(**kwargs):
        clock.advance(3.0)
        return 2

    monkeypatch.setattr(ingest, "harvest", fake_harvest)
    monkeypatch.setattr(ingest, "build_index", fake_index)
    summary = {}
    monkeypatch.setattr(
        ingest, "_write_run_summary", lambda **kwargs: summary.update(kwargs)
    )

    with caplog.at_level("INFO"):
        assert ingest.main(["--harvest", "--index"]) == 0
    assert summary["counts"]["stage_durations_s"] == {"harvest": 2.0, "index": 3.0}
    stage_lines = [
        record for record in caplog.records
        if record.getMessage() == "stage complete"
    ]
    durations = {
        record.extra_data["stage"]: record.extra_data["duration_s"]
        for record in stage_lines
    }
    assert durations == {"harvest": 2.0, "index": 3.0}

def test_main_assigns_one_run_id_to_pipeline_and_heartbeat_records(
    tmp_path, monkeypatch, caplog, ingest_settings
):
    data_dir = tmp_path / "data"
    ingest_settings(
        ingest_json_path=str(data_dir / "documents.json"),
        temp_dir=str(data_dir / "temp"),
    )
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    caplog.handler.addFilter(RunIdFilter())

    def fake_harvest(**kwargs):
        from ingestion.reporting import ProgressReporter

        # ProgressReporter enforces a 100 ms minimum heartbeat interval.
        reporter = ProgressReporter("harvest", interval_s=0.01)
        reporter.last_logged -= 1.0
        pulses = 0

        def wait(_seconds):
            nonlocal pulses
            pulses += 1
            return pulses > 1

        with reporter.heartbeat(lambda: (0, {"probe": "heartbeat"}), wait=wait):
            pass
        kwargs["stats"].update({
            "scanned": 1, "kept": 1, "dropped": {}, "dropped_total": 0,
        })
        return [{"title": "A"}]

    monkeypatch.setattr(ingest, "harvest", fake_harvest)

    with caplog.at_level("INFO"):
        assert ingest.main(["--harvest", "--fresh"]) == 0
        first_records = [
            record for record in caplog.records if record.name == "aisen.ingest"
        ]
        first_ids = {getattr(record, "run_id", None) for record in first_records}
        assert len(first_ids) == 1
        first_id = next(iter(first_ids))
        assert first_id

        heartbeat_records = [
            record for record in first_records
            if record.threadName.startswith("aisen-progress-harvest")
        ]
        assert heartbeat_records
        assert all(record.run_id == first_id for record in heartbeat_records)

        caplog.clear()
        assert ingest.main(["--harvest", "--fresh"]) == 0
        second_records = [
            record for record in caplog.records if record.name == "aisen.ingest"
        ]
        second_ids = {getattr(record, "run_id", None) for record in second_records}
        assert len(second_ids) == 1
        second_id = next(iter(second_ids))
        assert second_id
        assert second_id != first_id

    history = [
        json.loads(line)
        for line in (data_dir / "temp" / "history.json").read_text(encoding="utf-8").splitlines()
    ]
    assert [entry["run_id"] for entry in history] == [first_id, second_id]


def test_main_resets_run_context_after_keyboard_interrupt(
    tmp_path, monkeypatch, caplog, ingest_settings
):
    data_dir = tmp_path / "data"
    ingest_settings(
        ingest_json_path=str(data_dir / "documents.json"),
        temp_dir=str(data_dir / "temp"),
    )
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    caplog.handler.addFilter(RunIdFilter())

    def interrupt(**kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(ingest, "harvest", interrupt)

    with pytest.raises(KeyboardInterrupt):
        ingest.main(["--harvest"])

    marker = json.loads(
        (data_dir / "temp" / "ingest_in_progress.json").read_text(encoding="utf-8")
    )
    assert marker["status"] == "running"
    assert marker["run_id"]

    ingest.log.info("outside ingestion run", extra={"event": "external_log"})
    outside = next(
        record for record in reversed(caplog.records)
        if record.getMessage() == "outside ingestion run"
    )
    assert not hasattr(outside, "run_id")


def test_cli_entry_point_runs_under_python_dash_m():
    # The bug survived six refactor branches because no test ran the command the
    # way an operator does. Every other test imports `ingestion.cli.main`, which
    # registers it under the package name. `python -m` registers the package
    # under `__main__` and never under the package name, which the removed
    # `journal._write` lookup needed to find `_atomic_write`. Only a real
    # subprocess reproduces the registration.
    #
    # The run is done in-process with `runpy._run_module_as_main`, the same helper
    # CPython's `-m` invokes, so `__main__` is the package entry itself and
    # `ingestion` is absent from `sys.modules` -- exactly the shape that
    # broke. `runpy.run_module` is not used: it does not register the module under
    # `__main__` at all unless `alter_sys=True`, so it cannot reproduce `-m`
    # registration either way. `--help` would also pass without the fallback,
    # because argparse exits before any stage touches it; a `durable._atomic_write`
    # call is the load-bearing part, exercised without network, Chroma or model.
    script = (
        "import sys, types, tempfile, pathlib, shutil, runpy\n"
        "sys.argv = ['ingestion']\n"
        "try:\n"
        "    runpy._run_module_as_main('ingestion', alter_argv=False)\n"
        "except SystemExit:\n"
        "    pass\n"
        "assert 'ingestion.cli.main' in sys.modules\n"
        "# Precondition for the write below: registered as `__main__` only.\n"
        "from ingestion.support import durable\n"
        "tmpdir = pathlib.Path(tempfile.mkdtemp())\n"
        "try:\n"
        "    path = tmpdir / 'probe.json'\n"
        "    durable._atomic_write(path, 'hi')\n"
        "    assert path.read_text() == 'hi'\n"
        "finally:\n"
        "    shutil.rmtree(tmpdir, ignore_errors=True)\n"
        "print('ok')\n"
    )
    result = run_python("-c", script, timeout=60)
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    # The command an operator runs must at least parse.
    help_result = run_python("-m", "ingestion", "--help", timeout=60)
    assert help_result.returncode == 0, (
        f"stdout:\n{help_result.stdout}\nstderr:\n{help_result.stderr}"
    )


def test_python_m_ingestion_help_exits_zero():
    """`python -m ingestion --help` starts the entry point and renders help.

    Proves that: the module runs, `ingestion/__main__.py` imports, and argparse
    parses and exits cleanly with status 0.

    Does not prove operation without a dotenv file. `__main__.py` calls
    `load_dotenv(backend/.env)` unconditionally, and `run_python` forwards the
    parent environment, so this run has whatever the invoking shell has,
    including a present `backend/.env`.
    """
    result = run_python("-m", "ingestion", "--help", timeout=60)
    assert result.returncode == 0
