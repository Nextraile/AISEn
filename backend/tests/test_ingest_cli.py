"""CLI tests for ingestion.ingest.

Four concerns, one subject — the command:

- ingest CLI sequencing: ``build_parser`` and the order ``main`` runs stages in;
- locking: ``ingest_lock`` makes ``main`` single-writer;
- reporting: ``_write_run_summary``, called only by ``main``;
- ``python -m`` resolution: the package finds itself as ``__main__``.

Hazard: these tests patch stage functions as globals of ``ingestion/ingest.py``.
If ``main`` moves, the patches stop biting and the tests stay green while proving
nothing.
"""

import ast
import errno
import json
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path

import pytest

from common.log import EVENT_NAMES, RunIdFilter
from fakes import FakeRecord, make_metadata, write_documents
from ingestion import harvest as harvest_module
from ingestion import index as index_module
from ingestion import (
    ingest, journal, locking, paths, reporting, settings as ingestion_settings,
)

# ---------- ingest: build_parser and main sequencing ----------
def test_parser_accepts_allow_mass_delete():
    args = ingest.build_parser().parse_args(["--index", "--upsert", "--allow-mass-delete"])
    assert args.allow_mass_delete is True
    assert args.upsert is True
    # Refused by default: the guard is opt-in, never implicit.
    assert ingest.build_parser().parse_args(["--upsert"]).allow_mass_delete is False


def test_parser_defaults_json_to_the_derived_refined_corpus():
    # `--json` defaults to None so the index can derive `TEMP_DIR/refined.json`;
    # hard-coding a path here would pin it to `documents.json` again.
    assert ingest.build_parser().parse_args(["--index"]).json is None


def test_parser_names_progress_interval_units_explicitly():
    args = ingest.build_parser().parse_args(
        ["--harvest", "--progress-interval-seconds", "2"]
    )
    assert args.progress_interval_seconds == 2

    with pytest.raises(SystemExit) as exc_info:
        ingest.build_parser().parse_args(["--harvest", "--progress-every", "250"])
    assert exc_info.value.code == 2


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


def test_main_persists_greppable_oai_record_failure(tmp_path, monkeypatch, caplog):
    import dataclasses

    data_dir = tmp_path / "data"
    monkeypatch.setattr(
        ingestion_settings,
        "_current",
        dataclasses.replace(
            ingestion_settings.get(),
            ingest_json_path=str(data_dir / "temp" / "refined.json"),
            temp_dir=str(data_dir / "temp"),
        ),
    )
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())

    def blocked_sync(**kwargs):
        raise harvest_module.OAIRecordError(
            "OAI_RECORD_BLOCKED: record 'oai:test:broken' has no valid metadata"
        )

    monkeypatch.setattr(ingest, "incremental_harvest", blocked_sync)

    with caplog.at_level("ERROR"):
        assert ingest.main(["--sync"]) == 1

    # The marker is written beside the configured corpus, which is now the
    # filter's `refined.json` under `TEMP_DIR`.
    marker = json.loads(
        (data_dir / "temp" / "oai_sync_failure.json").read_text(encoding="utf-8")
    )
    assert marker["status"] == "blocked"
    assert marker["kind"] == "oai_record"
    assert marker["error_type"] == "OAIRecordError"
    assert "OAI_RECORD_BLOCKED" in marker["error"]
    blocked_logs = [
        record for record in caplog.records
        if record.getMessage() == "OAI SYNC BLOCKED"
    ]
    assert len(blocked_logs) == 1
    assert blocked_logs[0].extra_data["code"] == "OAI_RECORD_BLOCKED"
    assert blocked_logs[0].extra_data["scanned"] == 1
    assert blocked_logs[0].extra_data["kept"] == 0
    assert blocked_logs[0].extra_data["dropped_total"] == 1
    assert blocked_logs[0].extra_data["blocked_reason"] == "blocked"

def test_successful_sync_clears_previous_oai_failure_marker(
    tmp_path, monkeypatch, ingest_settings
):
    data_dir = tmp_path / "data"
    temp_dir = data_dir / "temp"
    temp_dir.mkdir(parents=True)
    # `--sync` refuses overrides, so the configured corpus must be the one the
    # index derives: the filter's `refined.json` under `TEMP_DIR`.
    ingest_settings(
        ingest_json_path=str(temp_dir / "refined.json"),
        temp_dir=str(temp_dir),
    )
    marker = temp_dir / "oai_sync_failure.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"status": "blocked"}), encoding="utf-8")
    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    monkeypatch.setattr(
        ingest,
        "incremental_harvest",
        lambda **kwargs: {
            "state": {
                "endpoint": ingestion_settings.SETTINGS.oai_endpoint,
                "granularity": "YYYY-MM-DD",
                "last_until": "2026-11-29",
            },
            "deleted_identifiers": [],
            "records_seen": 0,
            "records_added": 0,
            "records_removed": 0,
            "tombstones": 0,
            "invalid": 0,
            "from": "2026-11-27",
            "until": "2026-11-29",
        },
    )
    monkeypatch.setattr(ingest, "upsert_index", lambda **kwargs: 0)
    monkeypatch.setattr(ingest, "delete_index_records", lambda *args, **kwargs: 0)
    monkeypatch.setattr(ingest, "save_incremental_sync_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--sync"]) == 0
    assert not marker.exists()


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
    sync_state = {
        "endpoint": ingestion_settings.SETTINGS.oai_endpoint,
        "granularity": "YYYY-MM-DD",
        "last_until": "2026-11-29",
    }

    monkeypatch.setattr(ingest, "ingest_lock", lambda: nullcontext())
    monkeypatch.setattr(
        ingest,
        "incremental_harvest",
        lambda **kwargs: (
            events.append("harvest")
            or {
                "state": sync_state,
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

    def fake_save(state, **kwargs):
        events.append(("checkpoint", state))

    monkeypatch.setattr(ingest, "upsert_index", fake_upsert)
    monkeypatch.setattr(ingest, "delete_index_records", fake_delete)
    monkeypatch.setattr(ingest, "save_incremental_sync_state", fake_save)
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
    assert events[3] == ("checkpoint", sync_state)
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

    assert ingest.main(["--harvest"]) == 0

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


# ---------- locking: ingest_lock makes main single-writer ----------
def test_ingest_lock_refuses_a_second_writer(tmp_path):
    pytest.importorskip("fcntl")
    lock = tmp_path / ".ingest.lock"

    with locking.ingest_lock(lock):
        with pytest.raises(locking.IngestLocked, match="already running"):
            with locking.ingest_lock(lock):
                pass

    # Released: a later run can take the lock again.
    with locking.ingest_lock(lock):
        pass


def test_ingest_lock_reraises_a_real_io_error(tmp_path, monkeypatch):
    fcntl = pytest.importorskip("fcntl")
    lock = tmp_path / ".ingest.lock"

    def deny(handle, operation):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(fcntl, "flock", deny)

    with pytest.raises(OSError) as caught:
        with locking.ingest_lock(lock):
            pass

    assert caught.value.errno == errno.EIO
    assert not isinstance(caught.value, locking.IngestLocked)


# ---------- reporting: _write_run_summary, called only by main ----------
def test_run_summary_appends_to_history(tmp_path, ingest_settings):
    data_dir = tmp_path / "data"
    ingest_settings(
        ingest_json_path=str(data_dir / "d.json"),
        temp_dir=str(data_dir / "temp"),
    )

    reporting._write_run_summary(
        status="ok",
        stage="harvest",
        started_at="2026-01-01T00:00:00+00:00",
        duration_s=12.5,
        counts={"records": 5, "documents": 3},
        resume_from={"records": 200, "scanned": 800},
    )
    reporting._write_run_summary(
        status="ok",
        stage="index",
        started_at="2026-01-02T00:00:00+00:00",
        duration_s=3.0,
        counts={"records": 500},
    )

    # Append-only JSONL, one line per run, and the first entry survives intact.
    lines = (data_dir / "temp" / "history.json").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2

    first, second = (json.loads(line) for line in lines)
    assert first["records_harvested"] == 5
    assert first["documents_indexed"] == 3
    assert first["resume_from"] == {"records": 200, "scanned": 800}
    # A run that started from scratch says so, rather than omitting the key.
    assert second["resume_from"] is None
    assert second["stage"] == "index"


def test_run_summary_records_the_device_it_used(tmp_path, ingest_settings):
    data_dir = tmp_path / "data"
    ingest_settings(
        ingest_json_path=str(data_dir / "d.json"),
        temp_dir=str(data_dir / "temp"),
    )

    reporting._write_run_summary(
        status="ok",
        stage="index",
        started_at="2026-01-01T00:00:00+00:00",
        duration_s=1.0,
        counts={"documents": 3, "device": "cuda"},
    )
    # A no-op run loaded no model, so it has no device to name.
    reporting._write_run_summary(
        status="ok",
        stage="index",
        started_at="2026-01-02T00:00:00+00:00",
        duration_s=1.0,
        counts={"documents": 3},
    )

    first, second = [
        json.loads(line)
        for line in (data_dir / "temp" / "history.json").read_text(encoding="utf-8").splitlines()
    ]
    assert first["device"] == "cuda"
    assert second["device"] is None


# ---------- run bookkeeping is scoped to TEMP_DIR ----------
# A scratch `TEMP_DIR` used to still append to the live `data/history.json` and
# consume the live `data/ingest_in_progress.json`, because both were derived
# from `ingest_json_path`. These two tests pin the isolation.
def test_scratch_temp_dir_appends_to_its_own_history_only(tmp_path, ingest_settings):
    default_dir = tmp_path / "data"
    scratch_dir = tmp_path / "scratch"
    default_dir.mkdir()
    scratch_dir.mkdir()
    live = default_dir / "history.json"
    live.write_text('{"status": "ok", "records_harvested": 1}\n', encoding="utf-8")

    ingest_settings(temp_dir=str(scratch_dir))
    reporting._write_run_summary(
        status="ok",
        stage="harvest",
        started_at="2026-01-01T00:00:00+00:00",
        duration_s=1.0,
        counts={"records": 2},
    )

    scratch_lines = (scratch_dir / "history.json").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["records_harvested"] for line in scratch_lines] == [2]
    # The pre-existing entry in the default location is untouched, not appended to.
    assert live.read_text(encoding="utf-8") == '{"status": "ok", "records_harvested": 1}\n'


def test_scratch_temp_dir_neither_reads_nor_consumes_the_default_run_marker(
    tmp_path, ingest_settings, caplog
):
    default_dir = tmp_path / "data"
    scratch_dir = tmp_path / "scratch"
    default_dir.mkdir()
    scratch_dir.mkdir()
    live_marker = default_dir / "ingest_in_progress.json"
    live_marker.write_text(
        json.dumps(
            {
                "status": "running",
                "stage": "harvest",
                "started_at": "2026-01-01T00:00:00+00:00",
                "run_id": "earlier-failed-run",
            }
        ),
        encoding="utf-8",
    )

    ingest_settings(temp_dir=str(scratch_dir))
    with caplog.at_level("WARNING"):
        reporting.begin_run(
            started_at="2026-01-02T00:00:00+00:00",
            stage="harvest",
            run_id="scratch-run",
        )
        reporting.set_run_stage(
            started_at="2026-01-02T00:00:00+00:00",
            stage="embedding",
            run_id="scratch-run",
        )
        reporting.finish_run()

    # Nothing was reported about the stale run in the default location, and the
    # marker there still belongs to it.
    assert "earlier-failed-run" not in caplog.text
    assert json.loads(live_marker.read_text(encoding="utf-8"))["run_id"] == "earlier-failed-run"
    # The scratch run kept its own marker and then removed it.
    assert not (scratch_dir / "ingest_in_progress.json").exists()


# ---------- python -m: the package resolves itself as __main__ ----------
def test_journal_write_resolves_the_module_under_main(tmp_path):
    # The CLI registers the ingest module as `__main__`, never under its package
    # name; every other test reaches it through `from ingestion import ingest`,
    # so the suite never saw the `KeyError` this guards. A subprocess is needed
    # because this process already has `ingestion.ingest` in `sys.modules`, and
    # deleting it here would break the rest of the run.
    #
    # Two lookups go through `__main__`, and this one run has to prove both:
    # `journal._write` and `index._ingest_module()`. Each is read from disk, not
    # from a call log, so a module that resolves but writes the wrong path still
    # fails.
    document = {
        "title": "Judul",
        "description": "Abstrak",
        "title_normalized": "Judul",
        "description_normalized": "Abstrak",
        "filter_version": index_module.filter_version(),
        "creators": ["Penulis"],
        "url": "https://example.test/1",
        "oai_identifier": "oai:probe:1",
        "oai_datestamp": "2026-01-01T00:00:00Z",
    }
    data_path = tmp_path / "refined.json"
    data_path.write_text(json.dumps([document]), encoding="utf-8")
    db_path = tmp_path / "vector_db"
    temp_dir = tmp_path / "temp"
    journal_path = temp_dir / "harvested.jsonl"
    state_path = temp_dir / "index_state.json"
    script = (
        "import json, sys, types\n"
        "import ingestion.index as index\n"
        "import ingestion.journal as journal\n"
        "sys.modules.pop('ingestion.ingest', None)\n"
        "STORED = []\n"
        "class Model:\n"
        "    def encode(self, texts, **kwargs):\n"
        "        import numpy\n"
        "        return numpy.ones((len(texts), 3), dtype='float32')\n"
        "class Collection:\n"
        "    metadata = None\n"
        "    def get(self, **kwargs):\n"
        "        return {'ids': []}\n"
        "    def count(self):\n"
        "        return 1\n"
        "    def add(self, **kwargs):\n"
        "        STORED.extend(kwargs['ids'])\n"
        "class Client:\n"
        "    def get_collection(self, name):\n"
        "        return Collection()\n"
        "    def get_or_create_collection(self, name, metadata=None):\n"
        "        return Collection()\n"
        "    def delete_collection(self, name):\n"
        "        pass\n"
        # The shape `python -m ingestion.ingest` leaves behind: the module under
        # `__main__`, the only names the two lookups need.
        "main = types.ModuleType('__main__')\n"
        "main._atomic_write = journal._atomic_write\n"
        "main.chromadb = types.SimpleNamespace(\n"
        "    PersistentClient=lambda **kwargs: Client(),\n"
        ")\n"
        "sys.modules['__main__'] = main\n"
        # 1. `journal._write` -- the stage-1 artifact write is a real write.
        #    (`_write_harvest_journal_snapshot` is gone: sync no longer compacts
        #    the artifact, so this drives `_write` directly to keep proving the
        #    `__main__` fallback it depends on.)
        "journal._write(\n"
        f"    __import__('pathlib').Path({str(journal_path)!r}),\n"
        "    json.dumps({'oai_identifier': 'oai:probe:1', 'title': 'Judul'}) + '\\n',\n"
        ")\n"
        # 2. `index._ingest_module()` -- `build_index` touches it first at
        #    line 428; the run then writes the resume state through
        #    `journal._write`, so the file on disk proves both sites ran.
        "index.build_index(\n"
        f"    json_path={str(data_path)!r}, db_path={str(db_path)!r},\n"
        "    model=Model(), client=Client(), fresh=True,\n"
        f"    temp_dir={str(temp_dir)!r},\n"
        ")\n"
        "print(json.dumps(STORED))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert journal_path.read_text(encoding="utf-8") == json.dumps(
        {"oai_identifier": "oai:probe:1", "title": "Judul"},
        ensure_ascii=False,
    ) + "\n"
    stored = json.loads(result.stdout)
    assert len(stored) == 1 and stored[0].startswith("record_")


def test_cli_entry_point_runs_under_python_dash_m():
    # The bug survived six refactor branches because no test ran the command the
    # way an operator does. Every other test imports `ingestion.ingest`, which
    # registers it under the package name. `python -m` registers it as `__main__`
    # and never under the package name, and `journal._write` and
    # `index._ingest_module()` both need that fallback. Only a real subprocess
    # reproduces the registration.
    #
    # The run is done in-process with `runpy._run_module_as_main`, the same helper
    # CPython's `-m` invokes, so `__main__` is the ingest module itself and
    # `ingestion.ingest` is absent from `sys.modules` -- exactly the shape that
    # broke. `runpy.run_module` is not used: it does not register the module under
    # `__main__` at all unless `alter_sys=True`, so it cannot reproduce `-m`
    # registration either way. `--help` would also pass without
    # the fallback, because argparse exits before any stage touches it; the two
    # lookups are the load-bearing part, exercised below without network, Chroma
    # or the model.
    script = (
        "import sys, types, tempfile, pathlib, shutil, runpy\n"
        "sys.argv = ['ingestion.ingest']\n"
        "try:\n"
        "    runpy._run_module_as_main('ingestion.ingest', alter_argv=False)\n"
        "except SystemExit:\n"
        "    pass\n"
        "assert 'ingestion.ingest' not in sys.modules\n"
        "# Precondition for the lookups below: registered as `__main__` only.\n"
        "from ingestion import journal, index\n"
        "tmpdir = pathlib.Path(tempfile.mkdtemp())\n"
        "try:\n"
        "    path = tmpdir / 'probe.json'\n"
        "    journal._write(path, 'hi')\n"
        "    assert path.read_text() == 'hi'\n"
        "    fake = types.ModuleType('ingestion.ingest')\n"
        "    sys.modules['ingestion.ingest'] = fake\n"
        "    assert index._ingest_module() is fake\n"
        "    del sys.modules['ingestion.ingest']\n"
        "    assert index._ingest_module() is sys.modules['__main__']\n"
        "finally:\n"
        "    shutil.rmtree(tmpdir, ignore_errors=True)\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"

    # The command an operator runs must at least parse.
    help_result = subprocess.run(
        [sys.executable, "-m", "ingestion.ingest", "--help"],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert help_result.returncode == 0, (
        f"stdout:\n{help_result.stdout}\nstderr:\n{help_result.stderr}"
    )

def test_ingest_module_lookup_names_the_entry_point_when_both_keys_miss(
    monkeypatch,
):
    # Both lookups can miss: a test process that imported `ingestion.index`
    # without importing `ingestion.ingest`, and a `__main__` that is the test
    # runner rather than the CLI. The old body returned `None`, so the first
    # caller failed with `AttributeError: 'NoneType' object has no attribute
    # 'chromadb'` several frames away, naming Chroma instead of the entry point.
    #
    # Patch the `sys` name inside `index` with a stub, not the real `dict.get`
    # or the real `sys.modules`: either would break every other import in this
    # process. The stub only has to reject the two keys `_ingest_module` reads.
    class MissingModules:
        def get(self, name, default=None):
            return None

    class StubSys:
        modules = MissingModules()

    monkeypatch.setattr(index_module, "sys", StubSys)

    with pytest.raises(RuntimeError) as excinfo:
        index_module._ingest_module()

    assert "python -m ingestion.ingest" in str(excinfo.value)

def test_journal_write_lookup_names_the_entry_point_when_both_keys_miss(
    monkeypatch, tmp_path
):
    # `_write` reads both of the same keys `_ingest_module` does, and both can
    # miss in the same ways. The old body returned `None`, so the write failed
    # with `AttributeError: 'NoneType' object has no attribute '_atomic_write'`
    # from inside the write path -- after the harvest had already done its work.
    #
    # Patch the `sys` name inside `journal` with a stub, not the real `dict.get`
    # or the real `sys.modules`: either would break every other import in this
    # process. The stub only has to reject the two keys `_write` reads.
    class MissingModules:
        def get(self, name, default=None):
            return None

    class StubSys:
        modules = MissingModules()

    monkeypatch.setattr(journal, "sys", StubSys)

    with pytest.raises(RuntimeError) as excinfo:
        journal._write(tmp_path / "probe.json", "x")

    assert "python -m ingestion.ingest" in str(excinfo.value)


# ---------- run observability ----------

def test_run_summary_persists_run_and_stage_durations(tmp_path, monkeypatch):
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
    reporting._write_run_summary(
        status="ok",
        stage="index",
        started_at="2026-01-01T00:00:00+00:00",
        duration_s=8.0,
        counts={"stage_durations_s": {"harvest": 3.0, "index": 4.0}},
    )
    entry = json.loads((data_dir / "temp" / "history.json").read_text(encoding="utf-8"))
    assert entry["run_duration_s"] == 8.0
    assert entry["duration_s"] == 8.0
    assert entry["stage_durations_s"] == {"harvest": 3.0, "index": 4.0}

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
        with reporter.heartbeat(lambda: (0, {"probe": "heartbeat"})):
            time.sleep(0.15)
        reporter.report(1, force=True)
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


def test_run_marker_reports_interrupted_previous_stage(tmp_path, monkeypatch, caplog):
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

    reporting.begin_run(
        started_at="2026-12-01T00:00:00+00:00",
        stage="index",
        run_id="dead-run-123",
    )
    reporting.set_run_stage(
        started_at="2026-12-01T00:00:00+00:00",
        stage="embedding",
        run_id="dead-run-123",
    )

    with caplog.at_level("WARNING"):
        reporting.begin_run(
            started_at="2026-12-02T00:00:00+00:00",
            stage="harvest",
            run_id="new-run-456",
        )

    warning = next(
        record for record in caplog.records
        if record.getMessage() == "previous ingestion run did not complete"
    )
    assert warning.event == "ingest_previous_run_incomplete"
    assert warning.extra_data["previous_run_id"] == "dead-run-123"
    assert warning.extra_data["previous_started_at"] == "2026-12-01T00:00:00+00:00"
    assert warning.extra_data["previous_stage"] == "embedding"
    assert warning.extra_data["previous_status"] == "running"

    marker = json.loads(
        (data_dir / "temp" / "ingest_in_progress.json").read_text(encoding="utf-8")
    )
    assert marker == {
        "status": "running",
        "run_id": "new-run-456",
        "started_at": "2026-12-02T00:00:00+00:00",
        "stage": "harvest",
    }

def test_run_summary_compares_corpus_fingerprints(tmp_path, monkeypatch):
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

    reporting._write_run_summary(
        status="ok",
        stage="index",
        started_at="2026-12-01T00:00:00+00:00",
        duration_s=10.0,
        counts={"corpus_hash": "corpus-a"},
    )
    reporting._write_run_summary(
        status="ok",
        stage="upsert",
        started_at="2026-12-02T00:00:00+00:00",
        duration_s=5.0,
        counts={"corpus_hash": "corpus-b"},
    )

    first, second = [
        json.loads(line)
        for line in (data_dir / "temp" / "history.json").read_text(encoding="utf-8").splitlines()
    ]
    assert first["corpus_hash"] == "corpus-a"
    assert first["previous_corpus_hash"] is None
    assert first["corpus_changed"] is None
    assert second["corpus_hash"] == "corpus-b"
    assert second["previous_corpus_hash"] == "corpus-a"
    assert second["corpus_changed"] is True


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
