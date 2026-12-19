"""Paths and the `/ready` bookkeeping history/marker for `service.bookkeeping`."""

import importlib

from common import bookkeeping
from ingestion.support import paths as ingestion_paths
from service import main as app
from tests.support.service_fakes import (
    _no_history,
    _write_sync_failure_marker,
    make_client,
)

__all__ = ["_no_history", "_write_sync_failure_marker"]

def test_app_and_ingestion_share_one_definition_of_the_bookkeeping_paths():
    # The serving image ships no `ingestion/` package, so these used to be two
    # spellings kept honest by a test. They now come from one module: assert the
    # API constants and `ingestion.paths` both equal that module's answer, and
    # read the filenames from it rather than re-spelling them here.
    base = app.BOOKKEEPING_DIR

    assert app.HISTORY_PATH == bookkeeping.history_path(base)
    assert app.HISTORY_PATH == ingestion_paths.history_path(base)
    assert app.OAI_SYNC_FAILURE_PATH == bookkeeping.sync_failure_path(base)
    assert app.OAI_SYNC_FAILURE_PATH == ingestion_paths.sync_failure_path(base)
    assert app.HISTORY_PATH == base / bookkeeping.HISTORY_FILENAME
    assert app.OAI_SYNC_FAILURE_PATH == base / bookkeeping.SYNC_FAILURE_FILENAME

def test_bookkeeping_paths_resolve_under_temp_dir_default_and_explicit(tmp_path):
    # One place pins all three names: the default (configured `TEMP_DIR`) and an
    # explicit override, for the shared module and both callers.
    from common.config import SETTINGS

    default_dir = __import__("pathlib").Path(SETTINGS.temp_dir)
    scratch = tmp_path / "scratch"

    for temp_dir, base in ((None, default_dir), (scratch, scratch)):
        assert bookkeeping.history_path(temp_dir) == base / bookkeeping.HISTORY_FILENAME
        assert bookkeeping.run_marker_path(temp_dir) == base / bookkeeping.RUN_MARKER_FILENAME
        assert bookkeeping.sync_failure_path(temp_dir) == base / bookkeeping.SYNC_FAILURE_FILENAME
        assert ingestion_paths.history_path(temp_dir) == base / bookkeeping.HISTORY_FILENAME
        assert ingestion_paths.run_marker_path(temp_dir) == base / bookkeeping.RUN_MARKER_FILENAME
        assert ingestion_paths.sync_failure_path(temp_dir) == base / bookkeeping.SYNC_FAILURE_FILENAME

def test_temp_dir_env_puts_ready_and_cli_on_the_same_marker_file(tmp_path, monkeypatch):
    # Compose sets `TEMP_DIR` and bind-mounts one `../data` for both services,
    # so the marker the CLI writes must be the file `/ready` reads. Both resolve
    # through `common/bookkeeping.py`; reload with the env value in place, the
    # order Compose starts a process, and assert the two agree.
    from common import config as settings

    temp_dir = tmp_path / "compose-temp"
    monkeypatch.setenv("TEMP_DIR", str(temp_dir))
    try:
        importlib.reload(settings)
        reloaded = importlib.reload(app)

        assert reloaded.OAI_SYNC_FAILURE_PATH == bookkeeping.sync_failure_path(temp_dir)
        assert reloaded.OAI_SYNC_FAILURE_PATH == ingestion_paths.sync_failure_path(temp_dir)
        assert reloaded.OAI_SYNC_FAILURE_PATH == temp_dir / bookkeeping.SYNC_FAILURE_FILENAME
    finally:
        monkeypatch.delenv("TEMP_DIR", raising=False)
        importlib.reload(settings)
        importlib.reload(app)

def test_ready_reports_the_last_successful_ingest(tmp_path, monkeypatch):
    history = tmp_path / "history.json"
    history.write_text(
        "\n".join(
            [
                '{"status": "ok", "records_harvested": 200, "resume_from": null}',
                '{"status": "ok", "records_harvested": 500, "resume_from": {"records": 200}}',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(app, "HISTORY_PATH", history)

    body = make_client([0.1]).get("/ready").json()

    assert body["problems"] == []
    # The most recent run, not the first one.
    assert body["last_ingest"]["records_harvested"] == 500
    assert body["last_ingest"]["resume_from"] == {"records": 200}

def test_ready_skips_a_torn_final_line(tmp_path, monkeypatch):
    # An append interrupted mid-line must not be read as an ingest record.
    history = tmp_path / "history.json"
    history.write_text(
        '{"status": "ok", "records_harvested": 500}\n{"status": "ok", "records_har',
        encoding="utf-8",
    )
    monkeypatch.setattr(app, "HISTORY_PATH", history)

    body = make_client([0.1]).get("/ready").json()

    assert body["problems"] == []
    assert body["last_ingest"]["records_harvested"] == 500

def test_ready_exposes_blocked_oai_sync_without_failing_search_readiness(tmp_path, monkeypatch):
    import json

    marker = tmp_path / "oai_sync_failure.json"
    failure = {
        "status": "blocked",
        "kind": "oai_record",
        "error_type": "OAIRecordError",
        "error": "OAI_RECORD_BLOCKED: broken record",
        "occurred_at": "2026-11-30T00:00:00+00:00",
    }
    marker.write_text(json.dumps(failure), encoding="utf-8")
    monkeypatch.setattr(app, "OAI_SYNC_FAILURE_PATH", marker)

    response = make_client([0.1]).get("/ready")

    assert response.status_code == 200
    assert response.json()["problems"] == []
    assert response.json()["oai_sync_failure"] == failure

def test_ready_reports_no_oai_sync_failure_when_marker_is_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(
        app, "OAI_SYNC_FAILURE_PATH", tmp_path / "oai_sync_failure.json"
    )
    body = make_client([0.1]).get("/ready").json()
    assert body["oai_sync_failure"] is None

def test_ready_without_history_has_no_last_ingest(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "HISTORY_PATH", tmp_path / "history.json")
    body = make_client([0.1]).get("/ready").json()
    assert body["last_ingest"] is None

def test_ready_reports_last_ingest_wherever_history_path_points(tmp_path, monkeypatch):
    # `/ready` follows the configured path, not a hardcoded `data/` location.
    elsewhere = tmp_path / "scratch-temp"
    elsewhere.mkdir()
    history = elsewhere / "history.json"
    history.write_text(
        '{"status": "ok", "records_harvested": 42, "resume_from": null}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(app, "HISTORY_PATH", history)

    body = make_client([0.1]).get("/ready").json()

    assert body["problems"] == []
    assert body["last_ingest"]["records_harvested"] == 42

def test_real_marker_file_surfaces_on_ready(tmp_path, monkeypatch):
    # commit 1c02f30 moved `oai_sync_failure.json` from the ingest JSON's parent
    # to `TEMP_DIR`, behind `common/bookkeeping.py`. Nothing proved afterwards
    # that the file the CLI writes is the one `/ready` reads and the watcher
    # alerts on: every watcher test handed a dict straight to
    # `_observe_sync_failure`. This drives a real file through the chain.
    _marker, written = _write_sync_failure_marker(tmp_path, monkeypatch)

    body = make_client([0.1]).get("/ready").json()
    assert body["problems"] == []
    assert body["oai_sync_failure"] == written

def test_unlinking_the_marker_clears_it_from_ready(tmp_path, monkeypatch):
    # A successful sync unlinks the marker (`_clear_sync_failure`).
    marker, _written = _write_sync_failure_marker(tmp_path, monkeypatch)

    marker.unlink()
    body = make_client([0.1]).get("/ready").json()
    assert body["oai_sync_failure"] is None
