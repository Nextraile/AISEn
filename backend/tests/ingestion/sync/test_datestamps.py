"""`ingestion.sync.datestamps`: OAI datestamp parsing, formatting, and window overlap."""

from datetime import datetime, timezone
import json

from ingestion.harvest import records as records_module
from ingestion.sync import stage as sync_module
from ingestion.support import paths, settings as ingestion_settings
from tests.support.sync_fakes import (
    FakeIdentify,
    FakeSyncClient,
    _seed_record,
    seed_harvested,
)

def test_incremental_harvest_initial_window_uses_latest_baseline_datestamp(tmp_path):
    temp_dir = tmp_path / "temp"
    seed_harvested(temp_dir, [
        _seed_record("oai:test:older", "2026-11-20", receipt_index=0),
        _seed_record("oai:test:newest", "2026-11-27", receipt_index=1),
    ])
    client = FakeSyncClient([])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    result = sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=now,
        sickle_client=client,
    )

    # The newest baseline record anchors the first request; the one-day overlap
    # (day granularity) protects changes close to the end of the full harvest.
    assert result["from"] == "2026-11-26"
    assert client.request["from"] == "2026-11-26"


def test_incremental_harvest_initial_window_falls_back_without_baseline_datestamps(
    tmp_path,
):
    temp_dir = tmp_path / "temp"
    seed_harvested(temp_dir, [
        _seed_record("oai:test:no-date", "", receipt_index=0),
    ])
    client = FakeSyncClient([])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    result = sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=now,
        sickle_client=client,
    )

    assert result["from"] == "2020-01-01"
    assert client.request["from"] == "2020-01-01"


def test_incremental_harvest_reuses_the_saved_window(tmp_path):
    temp_dir = tmp_path / "temp"
    seed_harvested(
        temp_dir,
        [_seed_record("oai:test:existing", "2026-11-26", receipt_index=0)],
    )
    # The saved watermark lives in the harvest state file (`from`, already
    # reduced by one granularity unit) — stage 1 reads it there, not in the
    # legacy oai_sync_state.json.
    state_path = paths.harvest_paths(temp_dir)["state"]
    state_path.write_text(
        json.dumps({
            "schema": records_module.STATE_SCHEMA,
            "from": "2026-11-25",
            "from_granularity": "YYYY-MM-DD",
            "endpoint": ingestion_settings.SETTINGS.oai_endpoint,
        }),
        encoding="utf-8",
    )
    client = FakeSyncClient([])
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

    result = sync_module.incremental_harvest(
        temp_dir=temp_dir,
        now=now,
        sickle_client=client,
    )

    assert result["from"] == "2026-11-25"
    assert result["until"] == "2026-11-29"
    assert client.request["from"] == "2026-11-25"


def test_incremental_harvest_formats_second_granularity(tmp_path):
    temp_dir = tmp_path / "temp"
    seed_harvested(
        temp_dir,
        [_seed_record("oai:test:existing", "2026-11-26T00:00:00Z", receipt_index=0)],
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
        temp_dir=temp_dir,
        now=now,
        sickle_client=client,
    )

    assert result["from"] == "2026-11-25T23:59:59Z"
    assert result["until"] == "2026-11-29T12:34:56Z"
