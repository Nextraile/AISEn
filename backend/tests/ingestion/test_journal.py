"""Reading the `harvested.jsonl` artifact: `ingestion.journal`."""

import json

from ingestion import journal
from tests.ingestion.harvest.harvest_helpers import harvest_into, harvested_path, read_lines, record


# ---------- reading the artifact -------------------------------------------
def test_read_harvested_keeps_versions_and_reports_malformed_lines(tmp_path, caplog):
    path = tmp_path / "harvested.jsonl"
    path.write_text(
        chr(10).join([
            json.dumps({"oai_identifier": "oai:1", "receipt_index": 1}),
            json.dumps({"oai_identifier": "oai:1", "receipt_index": 5}),
            "{malformed",
            "null",
            "",
        ]),
        encoding="utf-8",
    )

    with caplog.at_level("INFO"):
        items, summary = journal._read_harvested(path)

    assert [item["receipt_index"] for item in items] == [1, 5]
    assert summary["scanned"] == 4
    assert summary["kept"] == 2
    assert summary["dropped"] == {"malformed_json": 1, "invalid_entry": 1}
    assert summary["dropped_total"] == 2
    assert summary["max_receipt_index"] == 5
    assert summary["scanned"] == summary["kept"] + summary["dropped_total"]


def test_harvest_survives_a_torn_artifact_line(tmp_path):
    harvested = harvested_path(tmp_path)
    harvested.parent.mkdir(parents=True)
    good = {
        "oai_identifier": "oai:utuh",
        "oai_datestamp": "2026-11-20",
        "deleted": False,
        "sets": [],
        "receipt_index": 0,
        "page_sha256": "",
        "dc_sha256": "hash",
        "dc": {},
    }
    harvested.write_text(
        json.dumps(good) + '\n{"oai_identifier": "terpo', encoding="utf-8"
    )

    items = harvest_into(tmp_path, target=10, records=[record("oai:baru", "Baru")])

    assert [item["oai_identifier"] for item in items] == ["oai:utuh", "oai:baru"]
    # The torn line is dropped from the rewritten artifact and counted.
    assert [line["oai_identifier"] for line in read_lines(tmp_path)] == [
        "oai:utuh", "oai:baru",
    ]
