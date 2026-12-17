"""Stage 1: the raw `harvested.jsonl` artifact.

Everything here asserts the contract: one JSON object per line, raw
Dublin Core, a global `receipt_index`, and a `dc_sha256` computed from the `dc`
payload alone. The old array/corpus tests are gone because stage 1 no longer
writes a filtered corpus; it writes `harvested.jsonl` and drops nothing.
"""

import json

import pytest

from ingestion.support import paths
from tests.ingestion.harvest.harvest_helpers import (
    harvest_into,
    harvest_paths,
    harvested_path,
    read_lines,
    record,
)
from tests.support.fakes import FakeRecord, make_metadata


DC_FIELDS = {
    "title", "creator", "subject", "description", "publisher", "contributor",
    "date", "type", "format", "identifier", "source", "language", "relation",
    "coverage", "rights",
}
RECORD_FIELDS = {
    "oai_identifier", "oai_datestamp", "deleted", "sets", "receipt_index",
    "page_sha256", "dc_sha256", "dc",
}


# ---------- artifact shape --------------------------------------------------
def test_harvest_writes_jsonl_not_an_array(tmp_path):
    items = harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:1", "Satu"), record("oai:2", "Dua")],
    )

    raw = harvested_path(tmp_path).read_text(encoding="utf-8")
    assert not raw.lstrip().startswith("[")
    lines = [json.loads(line) for line in raw.splitlines()]
    assert lines == items
    assert [line["oai_identifier"] for line in lines] == ["oai:1", "oai:2"]


def test_harvest_writes_raw_dublin_core_and_drops_unmapped_fields(tmp_path):
    metadata = make_metadata("Judul Asli", "Abstrak asli " + "x" * 60)
    metadata["subject"] = ["Teknik", "Air"]
    metadata["language"] = ["id"]
    metadata["unmapped_field"] = ["dropped"]

    harvest_into(
        tmp_path,
        target=10,
        records=[FakeRecord(metadata, identifier="oai:raw", datestamp="2026-11-28")],
    )

    entry = read_lines(tmp_path)[0]
    assert entry["dc"]["title"] == ["Judul Asli"]
    assert entry["dc"]["description"] == ["Abstrak asli " + "x" * 60]
    assert entry["dc"]["subject"] == ["Teknik", "Air"]
    assert entry["dc"]["language"] == ["id"]
    assert entry["dc"]["rights"] == []
    assert "unmapped_field" not in entry["dc"]


def test_harvest_omits_derived_display_fields(tmp_path):
    # No derived display fields are added at stage 1.
    harvest_into(tmp_path, target=10, records=[record("oai:1")])

    entry = read_lines(tmp_path)[0]
    assert "title" not in entry
    assert "url" not in entry
    assert "date" not in entry


def test_deleted_record_is_written_with_an_empty_dc(tmp_path):
    harvest_into(
        tmp_path,
        target=10,
        records=[FakeRecord(None, identifier="oai:gone", datestamp="2026-11-29", deleted=True)],
    )

    entry = read_lines(tmp_path)[0]
    assert entry["deleted"] is True
    assert entry["dc"] == {}
    assert entry["oai_identifier"] == "oai:gone"


def test_header_sets_are_written(tmp_path):
    harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:set", sets=["01", "02"])],
    )
    assert read_lines(tmp_path)[0]["sets"] == ["01", "02"]


def test_page_sha256_is_empty_for_an_injected_stream(tmp_path):
    harvest_into(tmp_path, target=10, records=[record("oai:1")])
    assert read_lines(tmp_path)[0]["page_sha256"] == ""


# ---------- receipt_index ---------------------------------------------------
def test_receipt_index_starts_at_zero_on_a_fresh_harvest(tmp_path):
    items = harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:1"), record("oai:2"), record("oai:3")],
    )

    assert [item["receipt_index"] for item in items] == [0, 1, 2]
    assert [line["receipt_index"] for line in read_lines(tmp_path)] == [0, 1, 2]


def test_receipt_index_continues_at_max_plus_one_on_resume(tmp_path):
    harvest_into(
        tmp_path,
        target=2,
        records=[record("oai:1"), record("oai:2")],
    )

    items = harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:1"), record("oai:2"), record("oai:3")],
    )

    assert [item["oai_identifier"] for item in items] == ["oai:1", "oai:2", "oai:3"]
    assert [item["receipt_index"] for item in items] == [0, 1, 2]


# ---------- filtering is gone ----------------------------------------------
def test_harvest_keeps_administrative_and_short_records(tmp_path):
    items = harvest_into(
        tmp_path,
        target=10,
        records=[
            record("oai:admin", "Penilaian Sejawat"),
            record("oai:short", "Tanpa Abstrak"),
            FakeRecord(make_metadata("pendek", "pendek"), identifier="oai:tiny"),
        ],
    )

    assert [item["oai_identifier"] for item in items] == [
        "oai:admin", "oai:short", "oai:tiny",
    ]


# ---------- target and resume ----------------------------------------------
def test_harvest_stops_at_target(tmp_path):
    records = [record(f"oai:{i}", f"J{i}") for i in range(10)]
    assert len(harvest_into(tmp_path, target=3, records=records)) == 3


def test_harvest_rejects_bad_target(tmp_path):
    with pytest.raises(ValueError, match="--target"):
        harvest_into(tmp_path, target=0, records=[])


def test_harvest_at_target_does_not_fetch_one_more(tmp_path):
    harvest_into(tmp_path, target=2, records=[record("oai:1"), record("oai:2")])

    again = harvest_into(tmp_path, target=2, records=[record("oai:x", "X")])

    assert [item["oai_identifier"] for item in again] == ["oai:1", "oai:2"]


def test_harvest_resumes_without_refetching(tmp_path):
    harvest_into(tmp_path, target=2, records=[record("oai:1"), record("oai:2")])

    # The endpoint offers the same two records from the top, plus one new one.
    items = harvest_into(
        tmp_path,
        target=3,
        records=[record("oai:1"), record("oai:2"), record("oai:3")],
    )

    assert [item["oai_identifier"] for item in items] == ["oai:1", "oai:2", "oai:3"]
    assert [item["receipt_index"] for item in items] == [0, 1, 2]


def test_records_without_an_identifier_are_still_kept(tmp_path):
    items = harvest_into(
        tmp_path,
        target=10,
        records=[FakeRecord(make_metadata("Tanpa ID", "a" * 60))],
    )
    assert [item["oai_identifier"] for item in items] == [""]
    assert len(read_lines(tmp_path)) == 1


def test_repeated_identifier_in_one_run_is_one_record(tmp_path):
    stats: dict = {}
    items = harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:dup", "Pertama"), record("oai:dup", "Kedua")],
        stats=stats,
    )

    assert [item["dc"]["title"] for item in items] == [["Pertama"]]
    assert stats["dropped"] == {"duplicate": 1}
    assert stats["scanned"] == stats["kept"] + stats["dropped_total"]


def test_a_changed_record_already_on_disk_is_kept_as_a_new_version(tmp_path):
    harvest_into(tmp_path, target=1, records=[record("oai:1", "Lama")])
    # With the state file gone the artifact alone holds the copy this fetch
    # supersedes, which is the re-fetch this test is about.
    harvest_paths(tmp_path)["state"].unlink()

    stats: dict = {}
    items = harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:1", "Baru")],
        stats=stats,
    )

    assert [item["dc"]["title"] for item in items] == [["Lama"], ["Baru"]]
    assert [item["receipt_index"] for item in items] == [0, 1]
    assert items[0]["dc_sha256"] != items[1]["dc_sha256"]
    assert stats["dropped"] == {}
    assert [line["dc"]["title"] for line in read_lines(tmp_path)] == [["Lama"], ["Baru"]]


def test_a_repeated_identifier_in_one_run_is_still_one_record(tmp_path):
    stats: dict = {}

    items = harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:dup", "Pertama"), record("oai:dup", "Kedua")],
        stats=stats,
    )

    assert [item["dc"]["title"] for item in items] == [["Pertama"]]
    assert [item["receipt_index"] for item in items] == [0]
    assert stats["dropped"] == {"duplicate": 1}
    assert stats["scanned"] == stats["kept"] + stats["dropped_total"]


def test_an_identical_record_already_on_disk_is_dropped_as_a_duplicate(tmp_path):
    harvest_into(tmp_path, target=1, records=[record("oai:1", "Sama")])
    # A crash replay: the page was written, the cursor was not, so the state
    # file is missing and the same page is fetched again.
    harvest_paths(tmp_path)["state"].unlink()

    stats: dict = {}
    items = harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:1", "Sama")],
        stats=stats,
    )

    assert len(items) == 1
    assert [line["dc"]["title"] for line in read_lines(tmp_path)] == [["Sama"]]
    assert stats["dropped"] == {"duplicate": 1}
    assert stats["scanned"] == stats["kept"] + stats["dropped_total"]


def test_a_deleted_flip_is_treated_as_a_change(tmp_path):
    harvest_into(tmp_path, target=1, records=[record("oai:1", "Hidup")])
    harvest_paths(tmp_path)["state"].unlink()

    stats: dict = {}
    items = harvest_into(
        tmp_path,
        target=10,
        records=[
            FakeRecord(None, identifier="oai:1", datestamp="2026-11-30", deleted=True)
        ],
        stats=stats,
    )

    assert [item["deleted"] for item in items] == [False, True]
    assert [item["receipt_index"] for item in items] == [0, 1]
    assert items[0]["dc_sha256"] != items[1]["dc_sha256"]
    assert stats["dropped"] == {}


# ---------- malformed records ----------------------------------------------
def test_harvest_skips_a_record_it_cannot_parse(tmp_path, caplog):
    class Exploding(dict):
        def get(self, key, default=None):
            if key == "title":
                raise TypeError("sequence item 1: expected str instance, NoneType found")
            return super().get(key, default)

    records = [
        record("oai:good1", "Baik 1"),
        FakeRecord(Exploding(make_metadata("Rusak", "a" * 60)), identifier="oai:bad"),
        record("oai:good2", "Baik 2"),
    ]
    stats: dict = {}

    with caplog.at_level("WARNING"):
        items = harvest_into(tmp_path, target=10, records=records, stats=stats)

    assert [item["oai_identifier"] for item in items] == ["oai:good1", "oai:good2"]
    assert stats["skipped"] == 1
    assert stats["dropped"] == {"parse_error": 1}

    skipped = [r for r in caplog.records if r.getMessage() == "harvest skipped record"]
    assert len(skipped) == 1
    assert skipped[0].extra_data == {
        "id": "oai:bad",
        "reason": "TypeError: sequence item 1: expected str instance, NoneType found",
    }


def test_harvest_skips_a_record_whose_metadata_raises(tmp_path, caplog):
    class RaisingMetadata:
        def __init__(self, identifier):
            self.header = type(
                "Header", (), {"identifier": identifier, "datestamp": "2026-11-28"}
            )()
            self.deleted = False

        @property
        def metadata(self):
            raise RuntimeError("boom")

    records = [
        record("oai:good1", "Baik 1"),
        RaisingMetadata("oai:bad"),
        record("oai:good2", "Baik 2"),
    ]
    stats: dict = {}

    with caplog.at_level("WARNING"):
        items = harvest_into(tmp_path, target=10, records=records, stats=stats)

    assert [item["oai_identifier"] for item in items] == ["oai:good1", "oai:good2"]
    assert stats["skipped"] == 1
    skipped = [r for r in caplog.records if r.getMessage() == "harvest skipped record"]
    assert skipped[0].extra_data == {
        "id": "oai:bad",
        "reason": "RuntimeError: boom",
    }


def test_harvest_final_counts_reconcile(tmp_path, caplog):
    class RaisingMetadata:
        def __init__(self, identifier):
            self.header = type(
                "Header", (), {"identifier": identifier, "datestamp": "2026-11-28"}
            )()
            self.deleted = False

        @property
        def metadata(self):
            raise RuntimeError("boom")

    records = [
        record("oai:kept", "Kept"),
        record("oai:kept", "Duplicate"),
        RaisingMetadata("oai:bad"),
    ]

    stats = {}
    with caplog.at_level("INFO"):
        items = harvest_into(tmp_path, target=10, records=records, stats=stats)

    complete = next(
        record for record in caplog.records
        if record.getMessage() == "harvest complete"
    )
    data = complete.extra_data
    assert data["scanned"] == 3
    assert data["kept"] == len(items) == 1
    assert data["dropped"] == {"duplicate": 1, "parse_error": 1}
    assert data["dropped_total"] == 2
    assert data["scanned"] == data["kept"] + data["dropped_total"]
    assert stats["dropped"] == data["dropped"]


# ---------- legacy state refusal -------------------------------------------
def test_harvest_refuses_a_legacy_harvest_state(tmp_path):
    temp = tmp_path / "temp"
    temp.mkdir()
    state_path = paths.harvest_paths(temp)["state"]
    state_path.write_text(
        json.dumps({"next_token": "offset=100", "scanned": 812, "valid": 2}),
        encoding="utf-8",
    )
    harvested = paths.pipeline_paths(temp).harvested
    harvested.write_text('{"oai_identifier": "oai:old"}\n', encoding="utf-8")

    with pytest.raises(ValueError) as excinfo:
        harvest_into(tmp_path, target=5, records=[])

    message = str(excinfo.value)
    assert str(state_path) in message
    assert "--fresh harvest" in message
    assert "journal, the state, and the corpus rebuilt from the new harvest alone" in message
    # Nothing is discarded by a refused run.
    assert harvested.exists()
    assert state_path.exists()


def test_fresh_harvest_discards_a_legacy_state(tmp_path):
    temp = tmp_path / "temp"
    temp.mkdir()
    state_path = paths.harvest_paths(temp)["state"]
    state_path.write_text(json.dumps({"valid": 2}), encoding="utf-8")

    items = harvest_into(
        tmp_path, target=10, records=[record("oai:new", "Baru")], fresh=True
    )

    assert [item["oai_identifier"] for item in items] == ["oai:new"]
    assert [line["oai_identifier"] for line in read_lines(tmp_path)] == ["oai:new"]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["schema"] == "harvested-v1"


# ---------- fresh -----------------------------------------------------------
def test_harvest_fresh_discards_the_artifact(tmp_path):
    harvest_into(tmp_path, target=1, records=[record("oai:old", "Lama")])

    items = harvest_into(
        tmp_path,
        target=10,
        records=[record("oai:new", "Baru")],
        fresh=True,
    )

    assert [item["oai_identifier"] for item in items] == ["oai:new"]
    assert [line["oai_identifier"] for line in read_lines(tmp_path)] == ["oai:new"]
    assert [line["receipt_index"] for line in read_lines(tmp_path)] == [0]


def test_harvest_fresh_logs_the_discarded_artifact(tmp_path, caplog):
    harvested = harvested_path(tmp_path)
    harvested.parent.mkdir(parents=True)
    harvested.write_text(
        json.dumps({"oai_identifier": "oai:1"}) + "\n"
        + json.dumps({"oai_identifier": "oai:2"}) + "\n",
        encoding="utf-8",
    )

    with caplog.at_level("INFO"):
        harvest_into(tmp_path, target=10, records=[], fresh=True)

    discarded = [
        record for record in caplog.records
        if record.getMessage() == "harvest artifact discarded"
    ]
    assert discarded
    assert discarded[0].extra_data == {
        "stage": "harvest_reset",
        "scanned": 2,
        "kept": 0,
        "dropped": {"fresh_reset": 2},
        "dropped_total": 2,
    }
    assert (
        discarded[0].extra_data["scanned"]
        == discarded[0].extra_data["kept"] + discarded[0].extra_data["dropped_total"]
    )


def test_harvest_fresh_without_an_artifact_is_silent(tmp_path, caplog):
    with caplog.at_level("INFO"):
        harvest_into(tmp_path, target=10, records=[], fresh=True)

    assert "harvest artifact discarded" not in caplog.text
