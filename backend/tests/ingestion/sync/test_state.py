"""`ingestion.sync.state`: the OAI sync-failure marker set and cleared by `main`."""

import dataclasses
import json
from contextlib import nullcontext

import pytest

from ingestion.cli import main as ingest
from ingestion.harvest import records as records_module
from ingestion.harvest.client import OAIRecordError
from ingestion.sync import stage as sync_module
from ingestion.support import paths, settings as ingestion_settings
from tests.support.fakes import make_metadata
from tests.support.sync_fakes import (
    FakeSyncClient,
    FakeSyncRecord,
    _seed_record,
    seed_harvested,
)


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


def test_incremental_harvest_does_not_advance_the_watermark_on_a_bad_record(tmp_path):
    # The watermark is only written after every record is read, so a blocked
    # record leaves the state file untouched and the window is retried next run.
    temp_dir = tmp_path / "temp"
    seed_harvested(
        temp_dir,
        [_seed_record("oai:test:existing", "2026-11-20", receipt_index=0)],
    )
    state_path = paths.harvest_paths(temp_dir)["state"]

    class BrokenRecord:
        deleted = False

        def __init__(self):
            self.header = type(
                "Header",
                (),
                {"identifier": "oai:test:broken", "datestamp": "2026-11-29"},
            )()

        @property
        def metadata(self):
            raise RuntimeError("metadata parser failed")

    with pytest.raises(
        OAIRecordError,
        match="OAI_RECORD_BLOCKED.*could not process record",
    ) as error:
        sync_module.incremental_harvest(
            temp_dir=temp_dir,
            sickle_client=FakeSyncClient([BrokenRecord()]),
        )

    assert error.value.records_seen == 1
    assert error.value.records_kept == 0
    assert error.value.dropped["parse_error"] == 1
    assert sum(error.value.dropped.values()) == 1
    assert not state_path.exists()


def test_incremental_harvest_refuses_without_a_baseline(tmp_path):
    client = FakeSyncClient([])

    with pytest.raises(ValueError, match="no baseline records"):
        sync_module.incremental_harvest(
            temp_dir=tmp_path / "temp",
            sickle_client=client,
        )

    assert client.request is None


def test_incremental_harvest_classifies_missing_header_fields_as_blocked(tmp_path):
    temp_dir = tmp_path / "temp"
    seed_harvested(
        temp_dir,
        [_seed_record("oai:test:existing", "2026-11-20", receipt_index=0)],
    )
    state_path = paths.harvest_paths(temp_dir)["state"]
    cases = [
        (FakeSyncRecord("", "2026-11-29", make_metadata("Missing ID", "a" * 60)),
         "without an identifier"),
        (FakeSyncRecord("oai:test:no-date", "", make_metadata("Missing date", "a" * 60)),
         "invalid datestamp"),
        (FakeSyncRecord("oai:test:bad-date", "not-a-date", make_metadata("Bad date", "a" * 60)),
         "invalid datestamp"),
    ]

    for record, message in cases:
        with pytest.raises(OAIRecordError, match=message):
            sync_module.incremental_harvest(
                temp_dir=temp_dir,
                sickle_client=FakeSyncClient([record]),
            )
        assert not state_path.exists()
