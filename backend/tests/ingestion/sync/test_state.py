"""`ingestion.sync.state`: the OAI sync-failure marker set and cleared by `main`."""

import dataclasses
import json
from contextlib import nullcontext

from ingestion.cli import main as ingest
from ingestion.harvest.client import OAIRecordError
from ingestion.support import settings as ingestion_settings


def test_main_persists_greppable_oai_record_failure(tmp_path, monkeypatch, caplog):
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
        raise OAIRecordError(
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
    monkeypatch.setattr(ingest, "_write_run_summary", lambda **kwargs: None)

    assert ingest.main(["--sync"]) == 0
    assert not marker.exists()
