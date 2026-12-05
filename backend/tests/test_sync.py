import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fakes import make_metadata, write_documents
from ingestion import harvest as harvest_module
from ingestion import (
    ingest, journal, paths, settings as ingestion_settings, sync as sync_module,
    sync_state,
)

# ---------- incremental sync ----------
class FakeSyncRecord:
    def __init__(self, identifier, datestamp, metadata=None, deleted=False):
        self.header = type(
            "Header",
            (),
            {"identifier": identifier, "datestamp": datestamp},
        )()
        self.metadata = metadata
        self.deleted = deleted


class FakeIdentify:
    def __init__(
        self,
        granularity="YYYY-MM-DD",
        earliest="2020-01-01",
        deleted_record="persistent",
    ):
        self.granularity = granularity
        self.earliestDatestamp = earliest
        self.deletedRecord = deleted_record


class FakeSyncClient:
    def __init__(self, records, identify=None):
        self.records = records
        self.identify = identify or FakeIdentify()
        self.request = None

    def Identify(self):
        return self.identify

    def ListRecords(self, **params):
        self.request = params
        return iter(self.records)


def test_incremental_harvest_merges_updates_additions_and_tombstones(tmp_path):
    output = tmp_path / "documents.json"
    existing = [
        {
            "title": "Old title",
            "creators": ["A"],
            "description": "old abstract",
            "url": "http://x/update.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:update",
            "oai_datestamp": "2026-11-20",
        },
        {
            "title": "Withdrawn",
            "creators": ["B"],
            "description": "removed abstract",
            "url": "http://x/delete.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:delete",
            "oai_datestamp": "2026-11-20",
        },
    ]
    write_documents(output, existing)
    client = FakeSyncClient([
        FakeSyncRecord(
            "oai:test:update",
            "2026-11-28",
            make_metadata(
                "Updated title",
                "updated abstract " + "a" * 60,
                creators=["New author"],
            ),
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
    temp_dir = tmp_path / "temp"
    stats = {}

    result = sync_module.incremental_harvest(
        output=output,
        temp_dir=temp_dir,
        now=now,
        sickle_client=client,
        stats=stats,
    )

    merged = json.loads(output.read_text(encoding="utf-8"))
    assert [item["oai_identifier"] for item in merged] == [
        "oai:test:update",
        "oai:test:new",
    ]
    assert merged[0]["title"] == "Updated title"
    assert merged[0]["creators"] == ["New author"]
    assert merged[1]["title"] == "New title"
    assert result["records_seen"] == 3
    assert result["scanned"] == 3
    assert result["records_kept"] == 2
    assert result["dropped"] == {"deleted": 1}
    assert result["dropped_total"] == 1
    assert result["scanned"] == result["records_kept"] + result["dropped_total"]
    assert result["records_added"] == 1
    assert result["records_removed"] == 1
    assert result["tombstones"] == 1
    assert result["deleted_identifiers"] == ["oai:test:delete"]
    assert result["from"] == "2026-11-18"
    assert result["until"] == "2026-11-29"
    assert client.request == {
        "metadataPrefix": "oai_dc",
        "from": "2026-11-18",
        "until": "2026-11-29",
    }
    assert not (temp_dir / "oai_sync_state.json").exists()
    assert stats["records_added"] == 1

    # A later --harvest must reconstruct the current synced corpus, not the
    # pre-sync records from an older append-only journal.
    journal_items, _ = journal._read_journal(paths.harvest_paths(temp_dir)["journal"])
    assert journal_items == merged
    harvested = harvest_module.harvest(
        target=len(merged),
        output=output,
        temp_dir=temp_dir,
        records=[],
    )
    assert harvested == merged
    assert json.loads(output.read_text(encoding="utf-8")) == merged

def test_incremental_harvest_writes_the_journal_before_the_corpus(
    tmp_path, monkeypatch
):
    # A crash between these two writes must leave the journal post-sync and the
    # corpus pre-sync; the reverse leaves the journal behind the corpus, which a
    # later --harvest resume would silently undo. Nothing else pins the order.
    output = write_documents(
        tmp_path / "documents.json",
        [
            {
                "title": "Old title",
                "creators": ["A"],
                "description": "old abstract",
                "url": "http://x/update.pdf",
                "date": "2024",
                "oai_identifier": "oai:test:update",
                "oai_datestamp": "2026-11-20",
            },
        ],
    )
    client = FakeSyncClient([
        FakeSyncRecord(
            "oai:test:update",
            "2026-11-28",
            make_metadata(
                "Updated title",
                "updated abstract " + "a" * 60,
                creators=["New author"],
            ),
        ),
    ])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    temp_dir = tmp_path / "temp"
    journal_path = paths.harvest_paths(temp_dir)["journal"]

    order = []
    original = ingest._atomic_write

    def spy(path, text):
        path = Path(path)
        if path == journal_path:
            order.append("journal")
        elif path == output:
            order.append("corpus")
        original(path, text)

    monkeypatch.setattr(ingest, "_atomic_write", spy)
    sync_module.incremental_harvest(
        output=output,
        temp_dir=temp_dir,
        now=now,
        sickle_client=client,
    )

    # Both writes happened, journal first.
    assert order == ["journal", "corpus"], order


def test_incremental_harvest_writes_the_journal_before_the_corpus_on_replay(
    tmp_path, monkeypatch
):
    # The replay path (a pending sync from an interrupted run) makes the same
    # two writes and must keep the same order.
    output = write_documents(
        tmp_path / "documents.json",
        [
            {
                "title": "Old title",
                "creators": ["A"],
                "description": "old abstract",
                "url": "http://x/update.pdf",
                "date": "2024",
                "oai_identifier": "oai:test:update",
                "oai_datestamp": "2026-11-20",
            },
        ],
    )
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    journal_path = paths.harvest_paths(temp_dir)["journal"]
    # A pending sync left behind by an interrupted run: the same shape
    # `incremental_harvest` writes, read back on the next call.
    updated = {
        "title": "Updated title",
        "creators": ["New author"],
        "description": "updated abstract " + "a" * 60,
        "url": "http://x/update.pdf",
        "date": "2024",
        "oai_identifier": "oai:test:update",
        "oai_datestamp": "2026-11-28",
    }
    pending = {
        "endpoint": ingestion_settings.get().oai_endpoint,
        "state": {"endpoint": ingestion_settings.get().oai_endpoint},
        "changes": [{"identifier": "oai:test:update", "item": updated}],
        "result": {"records_seen": 1},
    }
    paths.sync_pending_path(temp_dir).write_text(
        json.dumps(pending), encoding="utf-8"
    )

    order = []
    original = ingest._atomic_write

    def spy(path, text):
        path = Path(path)
        if path == journal_path:
            order.append("journal")
        elif path == output:
            order.append("corpus")
        original(path, text)

    monkeypatch.setattr(ingest, "_atomic_write", spy)
    sync_module.incremental_harvest(output=output, temp_dir=temp_dir)

    assert order == ["journal", "corpus"], order


def test_incremental_harvest_initial_window_uses_latest_baseline_datestamp(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [
            {
                "title": "Older",
                "creators": [],
                "description": "abstract",
                "url": "http://x/older.pdf",
                "date": "2024",
                "oai_identifier": "oai:test:older",
                "oai_datestamp": "2026-11-20",
            },
            {
                "title": "Newest",
                "creators": [],
                "description": "abstract",
                "url": "http://x/newest.pdf",
                "date": "2024",
                "oai_identifier": "oai:test:newest",
                "oai_datestamp": "2026-11-27",
            },
        ],
    )
    client = FakeSyncClient([])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    result = sync_module.incremental_harvest(
        output=output,
        temp_dir=tmp_path / "temp",
        now=now,
        sickle_client=client,
    )

    # The newest baseline record anchors the first request; the two-day
    # overlap protects changes close to the end of the full harvest.
    assert result["from"] == "2026-11-25"
    assert client.request["from"] == "2026-11-25"


def test_incremental_harvest_initial_window_falls_back_without_baseline_datestamps(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "No datestamp",
            "creators": [],
            "description": "abstract",
            "url": "http://x/no-date.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:no-date",
        }],
    )
    client = FakeSyncClient([])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    result = sync_module.incremental_harvest(
        output=output,
        temp_dir=tmp_path / "temp",
        now=now,
        sickle_client=client,
    )

    assert result["from"] == "2020-01-01"
    assert client.request["from"] == "2020-01-01"


def test_incremental_harvest_skips_invalid_records_without_deleting_existing(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "Existing paper",
            "creators": ["A"],
            "description": "Previously stored abstract " + "x" * 60,
            "url": "http://x/existing.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:existing",
            "oai_datestamp": "2026-11-20",
        }],
    )
    client = FakeSyncClient([
        FakeSyncRecord(
            "oai:test:existing",
            "2026-11-29",
            make_metadata("Existing paper", "temporarily missing abstract"),
        ),
        FakeSyncRecord(
            "oai:test:new-invalid",
            "2026-11-29",
            make_metadata("New paper", "short"),
        ),
    ])
    stats = {}

    result = sync_module.incremental_harvest(
        output=output,
        temp_dir=tmp_path / "temp",
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=client,
        stats=stats,
    )

    merged = json.loads(output.read_text(encoding="utf-8"))
    assert len(merged) == 1
    assert merged[0]["oai_identifier"] == "oai:test:existing"
    assert merged[0]["description"] == "Previously stored abstract " + "x" * 60
    assert result["invalid"] == 2
    assert result["skipped"] == 2
    assert result["records_added"] == 0
    assert result["records_removed"] == 0
    assert result["deleted_identifiers"] == []
    assert stats["invalid"] == 2
    assert stats["skipped"] == 2


def test_incremental_harvest_handles_no_records_match(tmp_path):
    from sickle.oaiexceptions import NoRecordsMatch

    original = [{
        "title": "Existing",
        "creators": ["A"],
        "description": "Existing abstract",
        "url": "http://x/existing.pdf",
        "date": "2024",
        "oai_identifier": "oai:test:existing",
        "oai_datestamp": "2026-11-20",
    }]
    output = write_documents(tmp_path / "documents.json", original)

    class EmptySyncClient(FakeSyncClient):
        def ListRecords(self, **params):
            self.request = params

            def empty_stream():
                raise NoRecordsMatch("No records match the requested date window")
                yield None

            return empty_stream()

    stats = {}
    result = sync_module.incremental_harvest(
        output=output,
        temp_dir=tmp_path / "temp",
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=EmptySyncClient([]),
        stats=stats,
    )

    assert json.loads(output.read_text(encoding="utf-8")) == original
    assert result["records_seen"] == 0
    assert result["records_added"] == 0
    assert result["records_removed"] == 0
    assert result["deleted_identifiers"] == []
    assert stats["skipped"] == 0


def test_incremental_harvest_reuses_overlapping_date_window(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "Existing",
            "creators": [],
            "description": "abstract",
            "url": "http://x/existing.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:existing",
            "oai_datestamp": "2026-11-26",
        }],
    )
    temp = tmp_path / "temp"
    temp.mkdir()
    (temp / "oai_sync_state.json").write_text(
        json.dumps({
            "endpoint": ingestion_settings.SETTINGS.oai_endpoint,
            "granularity": "YYYY-MM-DD",
            "last_until": "2026-11-27",
        }),
        encoding="utf-8",
    )
    client = FakeSyncClient([])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    result = sync_module.incremental_harvest(
        output=output,
        temp_dir=temp,
        now=now,
        sickle_client=client,
    )

    assert result["from"] == "2026-11-25"
    assert result["until"] == "2026-11-29"
    assert client.request["from"] == "2026-11-25"


def test_incremental_harvest_formats_second_granularity(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "Existing",
            "creators": [],
            "description": "abstract",
            "url": "http://x/existing.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:existing",
            "oai_datestamp": "2026-11-26T00:00:00Z",
        }],
    )
    client = FakeSyncClient(
        [],
        identify=FakeIdentify(
            granularity="YYYY-MM-DDThh:mm:ssZ",
            earliest="2020-01-01T00:00:00Z",
        ),
    )
    now = datetime(2026, 11, 29, 12, 34, 56, tzinfo=timezone.utc)

    result = sync_module.incremental_harvest(
        output=output,
        temp_dir=tmp_path / "temp",
        now=now,
        sickle_client=client,
    )

    assert result["from"] == "2026-11-24T00:00:00Z"
    assert result["until"] == "2026-11-29T12:34:56Z"


def test_incremental_harvest_replays_pending_changes_after_interruption(tmp_path, caplog):
    output = tmp_path / "documents.json"
    original = [{
        "title": "Withdrawn",
        "creators": ["B"],
        "description": "removed abstract",
        "url": "http://x/delete.pdf",
        "date": "2024",
        "oai_identifier": "oai:test:delete",
        "oai_datestamp": "2026-11-20",
    }]
    write_documents(output, original)
    client = FakeSyncClient([
        FakeSyncRecord(
            "oai:test:delete",
            "2026-11-29",
            metadata=None,
            deleted=True,
        ),
    ])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    first = sync_module.incremental_harvest(
        output=output,
        temp_dir=tmp_path / "temp",
        now=now,
        sickle_client=client,
    )
    pending_path = paths.sync_pending_path(tmp_path / "temp")
    assert pending_path.exists()
    assert first["deleted_identifiers"] == ["oai:test:delete"]

    # Simulate a crash after the pending journal was fsynced but before the
    # rewritten documents.json reached disk.
    output.write_text(json.dumps(original), encoding="utf-8")

    class NoNetworkClient:
        def Identify(self):
            raise AssertionError("pending sync must replay without calling OAI")

        def ListRecords(self, **params):
            raise AssertionError("pending sync must replay without calling OAI")

    with caplog.at_level("INFO"):
        replayed = sync_module.incremental_harvest(
            output=output,
            temp_dir=tmp_path / "temp",
            now=now,
            sickle_client=NoNetworkClient(),
        )

    assert replayed["deleted_identifiers"] == ["oai:test:delete"]
    assert replayed["state"] == first["state"]

    resume_line = next(
        record for record in caplog.records
        if record.getMessage() == "replayed pending incremental OAI sync"
    )
    resume_data = resume_line.extra_data
    assert resume_line.event == "resume"
    assert resume_data["stage"] == "sync"
    assert resume_data["done"] == 1
    assert resume_data["total"] == 1
    assert resume_data["percent"] == 100.0
    assert resume_data["rate_per_s"] is None
    assert resume_data["eta_s"] is None
    assert resume_data["reused"] == 1
    assert json.loads(output.read_text(encoding="utf-8")) == []
    journal_items, _ = journal._read_journal(
        paths.harvest_paths(tmp_path / "temp")["journal"]
    )
    assert journal_items == []

    sync_state.save_incremental_sync_state(
        replayed["state"],
        temp_dir=tmp_path / "temp",
    )
    assert not pending_path.exists()
    assert paths.sync_state_path(tmp_path / "temp").exists()

def test_incremental_harvest_refuses_legacy_documents(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "Legacy",
            "creators": [],
            "description": "abstract",
            "url": "http://x/legacy.pdf",
            "date": "2024",
        }],
    )
    client = FakeSyncClient([])

    with pytest.raises(ValueError, match="without OAI identifiers"):
        sync_module.incremental_harvest(
            output=output,
            temp_dir=tmp_path / "temp",
            sickle_client=client,
        )

    assert client.request is None


def test_incremental_harvest_does_not_advance_after_bad_record(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "Existing",
            "creators": [],
            "description": "abstract",
            "url": "http://x/existing.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:existing",
        }],
    )
    original = output.read_text(encoding="utf-8")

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
        harvest_module.OAIRecordError,
        match="OAI_RECORD_BLOCKED.*could not process record",
    ) as error:
        sync_module.incremental_harvest(
            output=output,
            temp_dir=tmp_path / "temp",
            sickle_client=FakeSyncClient([BrokenRecord()]),
        )

    assert error.value.records_seen == 1
    assert error.value.records_kept == 0
    assert error.value.dropped["parse_error"] == 1
    assert sum(error.value.dropped.values()) == 1
    assert output.read_text(encoding="utf-8") == original
    assert not (tmp_path / "temp" / "oai_sync_state.json").exists()

def test_incremental_harvest_classifies_missing_header_fields_as_blocked(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "Existing",
            "creators": [],
            "description": "abstract",
            "url": "http://x/existing.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:existing",
        }],
    )
    cases = [
        (FakeSyncRecord("", "2026-11-29", make_metadata("Missing ID", "a" * 60)),
         "without an identifier"),
        (FakeSyncRecord("oai:test:no-date", "", make_metadata("Missing date", "a" * 60)),
         "invalid datestamp"),
        (FakeSyncRecord("oai:test:bad-date", "not-a-date", make_metadata("Bad date", "a" * 60)),
         "invalid datestamp"),
    ]

    for record, message in cases:
        with pytest.raises(harvest_module.OAIRecordError, match=message):
            sync_module.incremental_harvest(
                output=output,
                temp_dir=tmp_path / "temp",
                sickle_client=FakeSyncClient([record]),
            )
        assert not (tmp_path / "temp" / "oai_sync_state.json").exists()


def test_incremental_sync_bounds_the_oai_request_with_a_timeout(
    tmp_path, monkeypatch
):
    output = write_documents(
        tmp_path / "documents.json",
        [{
            "title": "Baseline",
            "creators": ["A"],
            "description": "a" * 60,
            "url": "http://x/1.pdf",
            "date": "2024",
            "oai_identifier": "oai:test:baseline",
            "oai_datestamp": "2026-11-20",
        }],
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
        output=output,
        temp_dir=tmp_path / "temp",
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
    )

    assert harvest_module.settings.get().oai_request_timeout_seconds == 60
    assert (
        recorded["kwargs"]["timeout"]
        == harvest_module.settings.get().oai_request_timeout_seconds
    )


def test_incremental_sync_state_is_saved_only_on_explicit_commit(tmp_path):
    path = paths.sync_state_path(tmp_path)
    pending = paths.sync_pending_path(tmp_path)
    assert not path.exists()

    state = {
        "endpoint": ingestion_settings.SETTINGS.oai_endpoint,
        "granularity": "YYYY-MM-DD",
        "last_until": "2026-11-29",
    }
    pending.write_text(json.dumps({"pending": True}), encoding="utf-8")
    sync_state.save_incremental_sync_state(state, temp_dir=tmp_path)

    assert json.loads(path.read_text(encoding="utf-8")) == state
    assert not pending.exists()


# ---------- observability and drop accounting ----------

def test_incremental_sync_counts_every_drop_reason(tmp_path):
    output = write_documents(
        tmp_path / "documents.json",
        [
            {
                "title": "To withdraw", "creators": [], "description": "existing",
                "url": "http://x/delete.pdf", "date": "2024",
                "oai_identifier": "oai:test:delete", "oai_datestamp": "2026-11-20",
            },
            {
                "title": "Existing", "creators": [], "description": "existing",
                "url": "http://x/existing.pdf", "date": "2024",
                "oai_identifier": "oai:test:existing", "oai_datestamp": "2026-11-20",
            },
        ],
    )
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
            "oai:test:unsuitable", "2026-11-29",
            make_metadata("Too short", "tiny"),
        ),
        FakeSyncRecord(
            "oai:test:delete", "2026-11-29", metadata=None, deleted=True,
        ),
    ]
    result = sync_module.incremental_harvest(
        output=output,
        temp_dir=tmp_path / "temp",
        now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
        sickle_client=FakeSyncClient(records),
    )

    assert result["scanned"] == 4
    assert result["records_kept"] == 1
    assert result["dropped"] == {
        "deleted": 1, "unsuitable": 1, "duplicate": 1,
    }
    assert result["dropped_total"] == 3
    assert result["scanned"] == result["records_kept"] + result["dropped_total"]

def test_sync_initial_oai_requests_have_heartbeats(tmp_path, monkeypatch):
    import dataclasses
    import logging
    from threading import Event
    monkeypatch.setattr(
        ingestion_settings, "_current",
        dataclasses.replace(ingestion_settings.get(), progress_interval_seconds=0.1),
    )
    identify_seen = Event()
    list_records_seen = Event()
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
    output = write_documents(tmp_path / "documents.json", [{
        "title": "Baseline", "creators": [], "description": "abstract",
        "url": "http://x/base.pdf", "date": "2024",
        "oai_identifier": "oai:test:base", "oai_datestamp": "2026-11-20",
    }])
    handler = Handler()
    logger = logging.getLogger("aisen.ingest")
    logger.addHandler(handler)
    try:
        client = BlockingClient([])
        sync_module.incremental_harvest(
            output=output, temp_dir=tmp_path / "temp",
            now=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
            sickle_client=client,
        )
    finally:
        logger.removeHandler(handler)
