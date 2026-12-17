"""Harvest progress and resume reporting."""

import json

from ingestion import reporting
from ingestion.harvest import records as records_module
from ingestion.support import paths
from tests.ingestion.harvest.harvest_helpers import harvest_into, record
from tests.support.fakes import FakeRecord


# ---------- progress and resume reporting ----------------------------------
def test_harvest_accepts_a_custom_progress_interval(tmp_path):
    records = [record(f"oai:{i}", f"J{i}") for i in range(5)]
    items = harvest_into(
        tmp_path, target=10, records=records, progress_interval_seconds=2
    )
    assert len(items) == 5


def test_harvest_progress_is_time_based_and_reports_skips(
    tmp_path, monkeypatch, caplog
):
    ticks = iter([0.0, 1.1, 2.2, 3.3])
    monkeypatch.setattr(reporting.time, "monotonic", lambda: next(ticks))
    records = [
        FakeRecord(None, identifier="oai:d1", datestamp="2026-11-28", deleted=True),
        record("oai:kept", "Kept"),
        FakeRecord(None, identifier="oai:d2", datestamp="2026-11-28", deleted=True),
    ]
    with caplog.at_level("INFO"):
        harvest_into(
            tmp_path, target=10, records=records, progress_interval_seconds=1
        )

    lines = [
        record for record in caplog.records
        if record.getMessage() == "harvest progress"
    ]
    assert len(lines) >= 2


def test_harvest_resume_percent_never_exceeds_100(tmp_path, caplog):
    existing = [record(f"oai:{i}", f"Record {i}") for i in range(3)]
    _write_harvested(tmp_path / "temp", existing)

    with caplog.at_level("INFO"):
        result = harvest_into(tmp_path, target=2, records=[])
    resume = next(record for record in caplog.records if record.getMessage() == "harvest resume")
    assert len(result) == 3
    assert resume.extra_data["percent"] == 100.0


def _write_harvested(temp_dir, records):
    """Persist stage-1 lines the way `commit_page` does."""
    path = paths.pipeline_paths(temp_dir).harvested
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for index, item in enumerate(records):
        dc = records_module._dublin_core(item.metadata)
        payload = records_module._harvested_record(
            oai_identifier=item.header.identifier,
            oai_datestamp=item.header.datestamp,
            deleted=False,
            sets=[],
            receipt_index=index,
            page_sha256="",
            dc=dc,
        )
        lines.append(json.dumps(payload, ensure_ascii=False))
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path
