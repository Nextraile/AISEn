"""`ingestion.sync.stage`: incremental OAI-PMH 2.0 delta harvest and drop accounting."""

from datetime import datetime, timezone
import json
from pathlib import Path

from ingestion.harvest import client, records as records_module
from ingestion.sync import stage as sync_module
from ingestion.support import durable, paths, settings as ingestion_settings
from tests.support.fakes import make_metadata
from tests.support.sync_fakes import (
    FakeIdentify,
    FakeSyncClient,
    FakeSyncRecord,
    _seed_record,
    read_harvested,
    seed_harvested,
)

def test_incremental_harvest_appends_changes_and_tombstones(tmp_path):
    temp_dir = tmp_path / "temp"
    seed_harvested(temp_dir, [
        _seed_record("oai:test:update", "2026-11-20", receipt_index=0, title="Old title"),
        _seed_record("oai:test:delete", "2026-11-20", receipt_index=1, title="Withdrawn"),
    ])
    client = FakeSyncClient([
        FakeSyncRecord(
            "oai:test:update",
            "2026-11-28",
            make_metadata("Updated title", "updated abstract " + "a" * 60),
        ),
        FakeSyncRecord(
            "oai:test:new",
            "2026-11-29",
            make_metadata("New title", "new abstract " + "b" * 60),
        ),
        FakeSyncRecord(
            "oai:test:delete",
            "2026-11-29",
            metadata=None,
            deleted=True,
        ),
    ])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    stats = {}

    result = sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=now,
        sickle_client=client,
        stats=stats,
    )

    merged = read_harvested(temp_dir)
    # Stage 1 appends; version resolution belongs to stage 3. The two
    # new versions and the deletion tombstone are the receipt_index 2..4 lines.
    assert [item["oai_identifier"] for item in merged] == [
        "oai:test:update",
        "oai:test:delete",
        "oai:test:update",
        "oai:test:new",
        "oai:test:delete",
    ]
    assert [item["receipt_index"] for item in merged] == [0, 1, 2, 3, 4]
    assert merged[2]["dc"]["title"] == ["Updated title"]
    assert merged[4]["deleted"] is True
    assert result["records_seen"] == 3
    assert result["scanned"] == 3
    assert result["records_kept"] == 3
    assert result["dropped"] == {}
    assert result["dropped_total"] == 0
    assert result["scanned"] == result["records_kept"] + result["dropped_total"]
    assert result["records_added"] == 3
    assert result["records_removed"] == 1
    assert result["tombstones"] == 1
    assert result["deleted_identifiers"] == ["oai:test:delete"]
    assert result["from"] == "2026-11-19"
    assert result["until"] == "2026-11-29"
    assert client.request == {
        "metadataPrefix": "oai_dc",
        "from": "2026-11-19",
        "until": "2026-11-29",
    }
    assert stats["records_added"] == 3


def test_incremental_harvest_writes_the_artifact_before_the_watermark(
    tmp_path, monkeypatch
):
    # A crash between the two writes must leave the artifact updated and the
    # watermark old, so the next run replays the same window. The reverse would
    # advance the watermark past records that never landed.
    temp_dir = tmp_path / "temp"
    harvested = seed_harvested(
        temp_dir,
        [_seed_record("oai:test:update", "2026-11-20", receipt_index=0)],
    )
    state_path = paths.harvest_paths(temp_dir)["state"]
    client = FakeSyncClient([])

    order = []
    original = durable._atomic_write

    def spy(path, text):
        path = Path(path)
        if path == harvested:
            order.append("artifact")
        elif path == state_path:
            order.append("state")
        original(path, text)

    monkeypatch.setattr(durable, "_atomic_write", spy)
    sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=client,
    )

    assert order == ["artifact", "state"], order


def test_incremental_harvest_writes_the_artifact_before_the_watermark_on_replay(
    tmp_path, monkeypatch
):
    # A run that crashed after writing the artifact but before the watermark
    # replays the same window: the artifact is overwritten with the same delta
    # and the watermark only advances on the successful second pass.
    temp_dir = tmp_path / "temp"
    harvested = seed_harvested(
        temp_dir,
        [_seed_record("oai:test:update", "2026-11-20", receipt_index=0)],
    )
    state_path = paths.harvest_paths(temp_dir)["state"]
    # The interrupted run left an old watermark behind.
    state_path.write_text(
        json.dumps({
            "schema": records_module.STATE_SCHEMA,
            "from": "2026-11-19",
            "from_granularity": "YYYY-MM-DD",
            "endpoint": ingestion_settings.SETTINGS.oai_endpoint,
        }),
        encoding="utf-8",
    )
    client = FakeSyncClient([])

    order = []
    original = durable._atomic_write

    def spy(path, text):
        path = Path(path)
        if path == harvested:
            order.append("artifact")
        elif path == state_path:
            order.append("state")
        original(path, text)

    monkeypatch.setattr(durable, "_atomic_write", spy)
    sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=client,
    )

    assert order == ["artifact", "state"], order
    assert client.request["from"] == "2026-11-19"


def test_incremental_harvest_keeps_duplicates_within_one_run(tmp_path):
    temp_dir = tmp_path / "temp"
    seed_harvested(
        temp_dir,
        [_seed_record("oai:test:existing", "2026-11-20", receipt_index=0)],
    )
    client = FakeSyncClient([
        FakeSyncRecord(
            "oai:test:new",
            "2026-11-29",
            make_metadata("New record", "valid abstract " + "x" * 60),
        ),
        FakeSyncRecord(
            "oai:test:new",
            "2026-11-29",
            make_metadata("Duplicate", "valid abstract " + "y" * 60),
        ),
    ])
    stats = {}

    result = sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=client,
        stats=stats,
    )

    assert result["scanned"] == 2
    assert result["records_kept"] == 1
    assert result["dropped"] == {"duplicate": 1}
    assert result["dropped_total"] == 1
    assert result["scanned"] == result["records_kept"] + result["dropped_total"]
    assert stats["dropped"] == {"duplicate": 1}


def test_incremental_harvest_handles_no_records_match(tmp_path):
    from sickle.oaiexceptions import NoRecordsMatch

    temp_dir = tmp_path / "temp"
    seed_harvested(
        temp_dir,
        [_seed_record("oai:test:existing", "2026-11-20", receipt_index=0)],
    )
    before = read_harvested(temp_dir)

    class EmptySyncClient(FakeSyncClient):
        def ListRecords(self, **params):
            self.request = params

            def empty_stream():
                raise NoRecordsMatch("No records match the requested date window")
                yield None

            return empty_stream()

    stats = {}
    result = sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=EmptySyncClient([]),
        stats=stats,
    )

    assert read_harvested(temp_dir) == before
    assert result["records_seen"] == 0
    assert result["records_added"] == 0
    assert result["records_removed"] == 0
    assert result["deleted_identifiers"] == []
    assert stats["skipped"] == 0


def test_incremental_harvest_full_replaces_the_artifact(tmp_path):
    temp_dir = tmp_path / "temp"
    seed_harvested(temp_dir, [
        _seed_record("oai:test:old", "2026-11-20", receipt_index=0, title="Old"),
        _seed_record("oai:test:gone", "2026-11-20", receipt_index=1, title="Gone"),
    ])
    client = FakeSyncClient([
        FakeSyncRecord(
            "oai:test:kept",
            "2026-11-29",
            make_metadata("Kept", "kept abstract " + "a" * 60),
        ),
    ])

    result = sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=client,
        full=True,
    )

    merged = read_harvested(temp_dir)
    assert [item["oai_identifier"] for item in merged] == ["oai:test:kept"]
    assert merged[0]["receipt_index"] == 0
    assert result["full"] is True
    assert result["records_added"] == 1
    assert result["from"] == ""
    assert result["until"] == ""


def test_incremental_harvest_full_reports_hidden_edits(tmp_path, caplog):
    temp_dir = tmp_path / "temp"
    baseline = _seed_record(
        "oai:test:edited", "2026-11-20", receipt_index=0, title="Old abstract"
    )
    seed_harvested(temp_dir, [baseline])
    client = FakeSyncClient([
        FakeSyncRecord(
            "oai:test:edited",
            "2026-11-20",
            make_metadata("Old abstract", "rewritten abstract " + "z" * 60),
        ),
    ])

    with caplog.at_level("INFO"):
        result = sync_module.incremental_harvest(
            temp_dir=temp_dir,
            now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
            sickle_client=client,
            full=True,
        )

    # Same datestamp, different dc hash: the edit a datestamp window would miss.
    assert result["hidden_edits"] == 1
    line = next(
        record for record in caplog.records
        if record.getMessage() == "OAI full sync compared dc hashes"
    )
    assert line.event == "oai_sync_hidden_edits"
    assert line.extra_data["changed_dc_unchanged_datestamp"] == 1


def test_incremental_sync_bounds_the_oai_request_with_a_timeout(
    tmp_path, monkeypatch
):
    temp_dir = tmp_path / "temp"
    seed_harvested(
        temp_dir,
        [_seed_record("oai:test:baseline", "2026-11-20", receipt_index=0)],
    )
    recorded = {}

    class RecordingSickle:
        def __init__(self, endpoint, **kwargs):
            recorded["endpoint"] = endpoint
            recorded["kwargs"] = kwargs

        def Identify(self):
            return FakeIdentify()

        def ListRecords(self, **params):
            return iter([])

    import sickle

    monkeypatch.setattr(sickle, "Sickle", RecordingSickle)
    sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
    )

    assert client.settings.get().oai_request_timeout_seconds == 60
    assert (
        recorded["kwargs"]["timeout"]
        == client.settings.get().oai_request_timeout_seconds
    )


# ---------- observability and drop accounting ----------

def test_incremental_sync_counts_every_drop_reason(tmp_path):
    temp_dir = tmp_path / "temp"
    seed_harvested(temp_dir, [
        _seed_record("oai:test:delete", "2026-11-20", receipt_index=0, title="To withdraw"),
        _seed_record("oai:test:existing", "2026-11-20", receipt_index=1),
    ])
    records = [
        FakeSyncRecord(
            "oai:test:new", "2026-11-29",
            make_metadata("New record", "valid abstract " + "x" * 60),
        ),
        FakeSyncRecord(
            "oai:test:new", "2026-11-29",
            make_metadata("Duplicate", "valid abstract " + "y" * 60),
        ),
        FakeSyncRecord(
            "oai:test:delete", "2026-11-29", metadata=None, deleted=True,
        ),
    ]

    result = sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=FakeSyncClient(records),
    )

    # Stage 1 keeps the tombstone and drops only the in-run duplicate; there is
    # no suitability filter or deletion drop at this stage.
    assert result["scanned"] == 3
    assert result["records_kept"] == 2
    assert result["dropped"] == {"duplicate": 1}
    assert result["dropped_total"] == 1
    assert result["tombstones"] == 1
    assert result["scanned"] == result["records_kept"] + result["dropped_total"]


def test_sync_initial_oai_requests_have_heartbeats(tmp_path, monkeypatch):
    import dataclasses
    import logging
    from threading import Event
    from ingestion.reporting import ProgressReporter
    monkeypatch.setattr(
        ingestion_settings, "_current",
        dataclasses.replace(ingestion_settings.get(), progress_interval_seconds=0.1),
    )
    identify_seen = Event()
    list_records_seen = Event()
    pulses = 0
    original_heartbeat = ProgressReporter.heartbeat

    def pulsing_heartbeat(self, snapshot, wait=None):
        nonlocal pulses
        pulses = 0

        def pulsing_snapshot():
            self.last_logged -= 1.0
            return snapshot()

        def on_demand(_seconds):
            nonlocal pulses
            pulses += 1
            return pulses > 1

        return original_heartbeat(self, pulsing_snapshot, wait=on_demand)

    monkeypatch.setattr(ProgressReporter, "heartbeat", pulsing_heartbeat)
    class Handler(logging.Handler):
        def emit(self, record):
            if record.getMessage() == "OAI Identify request progress":
                identify_seen.set()
            elif record.getMessage() == "incremental harvest progress":
                list_records_seen.set()
    class BlockingClient(FakeSyncClient):
        def Identify(self):
            assert identify_seen.wait(timeout=1), "Identify request had no heartbeat"
            return self.identify
        def ListRecords(self, **params):
            assert list_records_seen.wait(timeout=1), "ListRecords request had no heartbeat"
            self.request = params
            return iter(self.records)
    temp_dir = tmp_path / "temp"
    seed_harvested(
        temp_dir,
        [_seed_record("oai:test:base", "2026-11-20", receipt_index=0)],
    )
    handler = Handler()
    logger = logging.getLogger("aisen.ingest")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        client = BlockingClient([])
        sync_module.incremental_harvest(
            temp_dir=temp_dir,
            now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
            sickle_client=client,
        )
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
