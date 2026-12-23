"""`ingestion.reporting`: `ProgressReporter` wall-clock updates and heartbeats."""

import json

from ingestion import reporting

def test_progress_reporter_heartbeat_runs_during_a_blocked_iterator(caplog, monkeypatch):
    import logging
    from threading import Event

    progress = reporting.ProgressReporter(
        "test", total=10, interval_s=0.1, message="blocked iterator progress"
    )
    progress.last_logged -= 1.0
    second_heartbeat = Event()
    pulses = 0

    def on_demand(_seconds):
        nonlocal pulses
        pulses += 1
        return pulses > 2

    original_heartbeat = reporting.ProgressReporter.heartbeat

    def heartbeat(self, snapshot, wait=None):
        def pulsing_snapshot():
            self.last_logged -= 1.0
            return snapshot()

        return original_heartbeat(self, pulsing_snapshot, wait=on_demand)

    monkeypatch.setattr(reporting.ProgressReporter, "heartbeat", heartbeat)

    class SecondHeartbeatHandler(logging.Handler):
        def __init__(self):
            super().__init__()
            self.count = 0

        def emit(self, record):
            if record.getMessage() == "blocked iterator progress":
                self.count += 1
                if self.count >= 2:
                    second_heartbeat.set()

    handler = SecondHeartbeatHandler()
    logger = logging.getLogger("aisen.ingest")
    logger.addHandler(handler)

    def blocked_items():
        assert second_heartbeat.wait(timeout=1), (
            "the background reporter did not emit two heartbeats while next() blocked"
        )
        yield "record"

    try:
        with caplog.at_level("INFO"):
            assert list(progress.iterate(
                blocked_items(), lambda: (0, {"kept": 0})
            )) == ["record"]
    finally:
        logger.removeHandler(handler)

    lines = [
        record for record in caplog.records
        if record.getMessage() == "blocked iterator progress"
    ]
    assert len(lines) >= 2
    assert all(record.extra_data["stage"] == "test" for record in lines)

def test_progress_reporter_emits_recurring_wall_clock_updates(monkeypatch, caplog):
    ticks = iter([0.0, 4.9, 5.0, 9.9, 10.0])
    monkeypatch.setattr(reporting.time, "monotonic", lambda: next(ticks))
    progress = reporting.ProgressReporter("test", total=10, interval_s=5)

    with caplog.at_level("INFO"):
        assert progress.report(1) is False
        assert progress.report(2) is True
        assert progress.report(3) is False
        assert progress.report(4) is True

    lines = [
        record for record in caplog.records
        if record.getMessage() == "test progress"
    ]
    assert len(lines) == 2
    assert all(record.event == "ingest_progress" for record in lines)
    assert [record.extra_data["done"] for record in lines] == [2, 4]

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

def test_run_summary_records_the_embed_dtype_and_model_window(
    tmp_path, ingest_settings
):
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
        counts={
            "documents": 3,
            "embed_dtype": "float32",
            "model_window": [128, 514],
        },
    )
    # A no-op run loaded no model, so it has neither to name.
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
    assert first["embed_dtype"] == "float32"
    assert first["model_window"] == [128, 514]
    assert second["embed_dtype"] is None
    assert second["model_window"] is None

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

# ---------- run observability ----------

def test_run_summary_persists_run_and_stage_durations(tmp_path, monkeypatch):
    import dataclasses

    from ingestion.support import settings as ingestion_settings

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
    assert entry["stage_durations_s"] == {"harvest": 3.0, "index": 4.0}

def test_run_marker_reports_interrupted_previous_stage(tmp_path, monkeypatch, caplog):
    import dataclasses

    from ingestion.support import settings as ingestion_settings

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

    from ingestion.support import settings as ingestion_settings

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
        stage="upsert",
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
