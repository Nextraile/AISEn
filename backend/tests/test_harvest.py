"""Stage 1: the raw `harvested.jsonl` artifact.

Everything here asserts the contract: one JSON object per line, raw
Dublin Core, a global `receipt_index`, and a `dc_sha256` computed from the `dc`
payload alone. The old array/corpus tests are gone because stage 1 no longer
writes a filtered corpus; it writes `harvested.jsonl` and drops nothing.
"""

import hashlib
import json

import pytest
import requests

from tests.support.fakes import FakeRecord, make_metadata
from ingestion.harvest import client, records as records_module, stage, xml
from ingestion.cli import main as ingest
from ingestion import journal, reporting
from ingestion.support import durable, paths


DC_FIELDS = {
    "title", "creator", "subject", "description", "publisher", "contributor",
    "date", "type", "format", "identifier", "source", "language", "relation",
    "coverage", "rights",
}
RECORD_FIELDS = {
    "oai_identifier", "oai_datestamp", "deleted", "sets", "receipt_index",
    "page_sha256", "dc_sha256", "dc",
}


# ---------- helpers ---------------------------------------------------------
def harvest_into(tmp_path, **kwargs):
    """Harvest with its resume state confined to `tmp_path`, as production does."""
    kwargs["temp_dir"] = tmp_path / "temp"
    return stage.harvest(**kwargs)


def harvested_path(tmp_path):
    return paths.pipeline_paths(tmp_path / "temp").harvested

def harvest_paths(tmp_path):
    return paths.harvest_paths(tmp_path / "temp")

def read_lines(tmp_path):
    path = harvested_path(tmp_path)
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def record(identifier, title="Judul", datestamp="2026-11-28", sets=None, **metadata_kwargs):
    return FakeRecord(
        make_metadata(title, "a" * 60, **metadata_kwargs),
        identifier=identifier,
        datestamp=datestamp,
        sets=sets,
    )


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


def test_harvested_line_has_exactly_the_plan_fields(tmp_path):
    harvest_into(tmp_path, target=10, records=[record("oai:1")])

    entry = read_lines(tmp_path)[0]
    assert set(entry) == RECORD_FIELDS
    assert set(entry["dc"]) == DC_FIELDS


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


# ---------- dc_sha256 -------------------------------------------------------
def test_dc_sha256_matches_the_plan_formula(tmp_path):
    dc = records_module._dublin_core(
        make_metadata("Judul", "Abstrak " + "x" * 60)
    )
    expected = hashlib.sha256(
        json.dumps(
            {"dc": dc, "deleted": False},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    assert records_module._dc_sha256(dc, False) == expected


def test_dc_sha256_is_stable_for_identical_dc():
    dc = {"title": ["A"], "creator": ["B"]}
    assert records_module._dc_sha256(dc, False) == records_module._dc_sha256(
        dict(dc), False
    )


def test_dc_sha256_changes_when_one_value_changes():
    before = {"title": ["A"], "creator": ["B"]}
    after = {"title": ["A", "C"], "creator": ["B"]}
    assert records_module._dc_sha256(before, False) != records_module._dc_sha256(
        after, False
    )


def test_dc_sha256_includes_the_deleted_flag():
    dc = {"title": ["A"]}
    assert records_module._dc_sha256(dc, False) != records_module._dc_sha256(
        dc, True
    )


# ---------- U+FFFE repair ---------------------------------------------------
def test_strip_illegal_xml_chars_removes_ufffe_and_counts_it():
    raw = b"<x>a\xef\xbf\xbeb</x>"

    repaired, removed = xml._strip_illegal_xml_chars(raw)

    assert removed == [0xFFFE]
    assert b"\xef\xbf\xbe" not in repaired
    assert repaired == b"<x>ab</x>"


def test_strip_illegal_xml_chars_leaves_legal_bytes_alone():
    raw = "<x>é &amp; 𝄞</x>".encode("utf-8")
    repaired, removed = xml._strip_illegal_xml_chars(raw)
    assert removed == []
    assert repaired == raw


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


# ---------- OAI page boundaries --------------------------------------------
class FakeRequest:
    def __init__(self, token):
        self.attrib = {"resumptionToken": token} if token else {}


class FakePageXML:
    """The parts of an OAI-PMH response the harvester reads."""

    def __init__(self, request_token, record_count):
        self._request_token = request_token
        self._record_count = record_count

    def find(self, tag):
        return FakeRequest(self._request_token) if tag.endswith("request") else None

    def findall(self, tag):
        return [object()] * self._record_count


class FakeOaiResponse:
    def __init__(self, xml):
        self.xml = xml


class FakeToken:
    def __init__(self, token):
        self.token = token


class FakePagedStream:
    """Mimics the two sickle behaviours the resume design depends on.

    * the parsed response carries its own `<request resumptionToken="...">`
      naming the page being read -- this is the cursor a resume must send back;
    * `resumption_token` already names the NEXT page before the current page's
      first record is yielded, so storing it skips a page on resume.
    """

    def __init__(self, pages):
        self.pages = pages
        self.oai_response = None
        self.resumption_token = None
        self._records = self._iterate()

    def _set_page(self, number):
        page = self.pages[number]
        request_token = None if number == 0 else f"offset={number * 100}"
        self.oai_response = FakeOaiResponse(FakePageXML(request_token, len(page)))
        self.resumption_token = FakeToken(f"offset={(number + 1) * 100}")

    def _iterate(self):
        for number, page in enumerate(self.pages):
            self._set_page(number)
            for item in page:
                yield item

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._records)


def paged(title_prefix, count):
    return [
        record(f"oai:{title_prefix}{i}", f"{title_prefix}{i}")
        for i in range(count)
    ]


def test_harvest_commits_the_cursor_at_each_page_boundary(tmp_path, monkeypatch):
    # The cursor advances per page, not only at the end: that is what makes an
    # interrupted run resume instead of re-fetching the whole corpus.
    stream = FakePagedStream([paged("A", 2), paged("B", 2), paged("C", 2)])

    seen = []
    original = durable._atomic_write

    def spy(path, text):
        if path.name == "harvest_state.json":
            seen.append(json.loads(text))
        original(path, text)

    monkeypatch.setattr(durable, "_atomic_write", spy)
    harvest_into(tmp_path, target=100, records=stream)

    assert [entry["next_token"] for entry in seen] == [
        None,
        "offset=100",
        "offset=200",
    ]
    assert [entry["written"] for entry in seen] == [2, 4, 6]


def test_page_cursor_advances_even_when_a_record_on_the_page_is_skipped(
    tmp_path, monkeypatch
):
    # A skipped record still counts against the page, so the cursor may not move
    # until the whole response has been accounted for or a resume loses records.
    class Exploding(dict):
        def get(self, key, default=None):
            if key == "title":
                raise TypeError("boom")
            return super().get(key, default)

    pages = [
        [record("oai:a0"), record("oai:a1")],
        [
            FakeRecord(Exploding(make_metadata("x", "a" * 60)), identifier="oai:b0"),
            record("oai:b1"),
        ],
    ]

    seen = []
    original = durable._atomic_write

    def spy(path, text):
        if path.name == "harvest_state.json":
            seen.append(json.loads(text))
        original(path, text)

    monkeypatch.setattr(durable, "_atomic_write", spy)
    harvest_into(tmp_path, target=100, records=FakePagedStream(pages))

    assert [entry["next_token"] for entry in seen] == [None, "offset=100"]
    assert [entry["scanned"] for entry in seen] == [2, 4]
    assert [entry["written"] for entry in seen] == [2, 3]


def test_harvest_cursor_names_the_page_read_not_the_next_one(tmp_path):
    pages = [paged("A", 2), paged("B", 2)]
    harvest_into(tmp_path, target=3, records=FakePagedStream(pages))

    state = json.loads(
        (tmp_path / "temp" / "harvest_state.json").read_text(encoding="utf-8")
    )
    # Stopped mid-page-2 (2 from A + 1 from B), so the page being read is still
    # page 2 -- and sickle's own token says offset=200, i.e. page 3.
    assert state["next_token"] == "offset=100"
    assert state["written"] == 3


def test_harvest_resume_sends_the_saved_cursor(tmp_path, monkeypatch):
    pages = [paged("A", 2), paged("B", 2)]
    harvest_into(tmp_path, target=3, records=FakePagedStream(pages))

    asked = {}

    class FakeSickle:
        def __init__(self, endpoint, **kwargs):
            pass

        def ListRecords(self, **params):
            asked.update(params)
            return iter([record("oai:z", "Z")])

    import sickle

    monkeypatch.setattr(sickle, "Sickle", FakeSickle)
    items = harvest_into(tmp_path, target=5, records=None)

    assert asked["resumptionToken"] == "offset=100"
    assert asked["metadataPrefix"] == "oai_dc"
    assert [item["oai_identifier"] for item in items] == [
        "oai:A0", "oai:A1", "oai:B0", "oai:z",
    ]


def test_harvest_first_page_has_no_cursor_to_resume_from(tmp_path, monkeypatch):
    harvest_into(tmp_path, target=10, records=FakePagedStream([paged("A", 2)]))

    state = json.loads(
        (tmp_path / "temp" / "harvest_state.json").read_text(encoding="utf-8")
    )
    assert state["next_token"] is None

    asked = {}

    class FakeSickle:
        def __init__(self, endpoint, **kwargs):
            pass

        def ListRecords(self, **params):
            asked.update(params)
            return iter([record("oai:z", "Z")])

    import sickle

    monkeypatch.setattr(sickle, "Sickle", FakeSickle)
    harvest_into(tmp_path, target=3, records=None)

    assert "resumptionToken" not in asked


def test_harvest_bounds_the_oai_request_with_a_timeout(tmp_path, monkeypatch):
    recorded = {}

    class FakeSickle:
        def __init__(self, endpoint, **kwargs):
            recorded["endpoint"] = endpoint
            recorded["kwargs"] = kwargs

        def ListRecords(self, **params):
            return iter([])

    import sickle

    monkeypatch.setattr(sickle, "Sickle", FakeSickle)
    harvest_into(tmp_path, target=1, records=None)

    assert client.settings.get().oai_request_timeout_seconds == 60
    assert (
        recorded["kwargs"]["timeout"]
        == client.settings.get().oai_request_timeout_seconds
    )


def test_harvest_initial_sickle_request_has_heartbeat(tmp_path, monkeypatch, caplog):
    from threading import Event
    import logging

    heartbeat_seen = Event()

    class Handler(logging.Handler):
        def emit(self, record):
            if record.getMessage() == "harvest progress":
                heartbeat_seen.set()

    handler = Handler()
    logger = logging.getLogger("aisen.ingest")
    logger.addHandler(handler)

    def blocked_default_records(endpoint, token=None):
        assert heartbeat_seen.wait(timeout=1), "initial OAI request had no heartbeat"
        return []

    original_heartbeat = reporting.ProgressReporter.heartbeat
    pulses = 0

    def pulsing_heartbeat(self, snapshot, wait=None):
        nonlocal pulses
        self.last_logged -= 1.0

        def on_demand(_seconds):
            nonlocal pulses
            pulses += 1
            return pulses > 2

        return original_heartbeat(self, snapshot, wait=on_demand)

    monkeypatch.setattr(reporting.ProgressReporter, "heartbeat", pulsing_heartbeat)
    monkeypatch.setattr(client, "_default_records", blocked_default_records)
    try:
        with caplog.at_level("INFO"):
            harvest_into(tmp_path, target=1, progress_interval_seconds=0.1)
    finally:
        logger.removeHandler(handler)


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


# ---------- durable write ---------------------------------------------------
def test_atomic_write_fsyncs_the_directory(tmp_path, monkeypatch):
    seen = []
    original = durable._fsync_directory

    def record(directory):
        seen.append(directory)
        return original(directory)

    monkeypatch.setattr(durable, "_fsync_directory", record)
    sub = tmp_path / "sub"
    sub.mkdir()

    durable._atomic_write(sub / "file.txt", "x")

    assert seen == [sub]
    assert (sub / "file.txt").read_text(encoding="utf-8") == "x"
    assert durable._fsync_directory(tmp_path / "does-not-exist") is None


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


# ---------- page fetch retry ------------------------------------------------
class _PageClient:
    """A client whose `harvest` returns `response` or raises `errors` in order.

    Sickle's iterator reaches `_RepairingClient.harvest` once per page, so a fake
    client with the same surface is enough to drive the retry directly.
    """

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def harvest(self, **params):
        self.calls += 1
        outcome = self.responses.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

class _Page:
    def __init__(self, content=b"<OAI-PMH/>"):
        self.http_response = type("HTTP", (), {"content": content})()

def _connection_error():
    return requests.exceptions.ConnectionError("Read timed out.")

def _http_error(status):
    response = type("Resp", (), {"status_code": status})()
    return requests.exceptions.HTTPError(f"{status} error", response=response)

def _patch_sleep(monkeypatch):
    delays = []
    monkeypatch.setattr(client.time, "sleep", delays.append)
    return delays

def test_page_fetch_retries_a_connection_error_then_returns_the_page(monkeypatch, caplog):
    _patch_sleep(monkeypatch)
    page = _Page()
    wrapper = client._RepairingClient(_PageClient([_connection_error(), page]))

    with caplog.at_level("WARNING"):
        result = wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert result is page
    retries = [r for r in caplog.records if r.event == "harvest_page_retry"]
    assert len(retries) == 1
    assert retries[0].levelname == "WARNING"
    assert retries[0].extra_data["page"] == 1
    assert retries[0].extra_data["attempt"] == 1
    assert retries[0].extra_data["error_type"] == "ConnectionError"
    assert retries[0].extra_data["token"] == "-"

def test_page_fetch_raises_after_max_attempts_naming_page_and_count(monkeypatch):
    _patch_sleep(monkeypatch)
    wrapper = client._RepairingClient(
        _PageClient([_connection_error() for _ in range(client.HARVEST_PAGE_ATTEMPTS)])
    )

    with pytest.raises(RuntimeError) as excinfo:
        wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert "page 1" in str(excinfo.value)
    assert f"{client.HARVEST_PAGE_ATTEMPTS} attempts" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, requests.exceptions.ConnectionError)

def test_page_fetch_does_not_retry_no_records_match(monkeypatch):
    _patch_sleep(monkeypatch)
    from sickle.oaiexceptions import NoRecordsMatch

    inner = _PageClient([NoRecordsMatch("no records")])
    wrapper = client._RepairingClient(inner)

    with pytest.raises(NoRecordsMatch):
        wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert inner.calls == 1

@pytest.mark.parametrize(
    "status, calls",
    [(400, 1), (503, 2)],
)
def test_page_fetch_retries_only_server_errors(monkeypatch, status, calls):
    _patch_sleep(monkeypatch)
    outcomes = [_http_error(status), _Page()]
    inner = _PageClient(outcomes)
    wrapper = client._RepairingClient(inner)

    if calls == 1:
        with pytest.raises(requests.exceptions.HTTPError):
            wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")
    else:
        assert wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc") is not None

    assert inner.calls == calls

def test_page_fetch_success_makes_exactly_one_client_call(monkeypatch):
    delays = _patch_sleep(monkeypatch)
    inner = _PageClient([_Page()])
    wrapper = client._RepairingClient(inner)

    wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert inner.calls == 1
    assert delays == []

def test_page_fetch_backoff_delays_double(monkeypatch):
    delays = _patch_sleep(monkeypatch)
    inner = _PageClient([_connection_error() for _ in range(client.HARVEST_PAGE_ATTEMPTS)])
    wrapper = client._RepairingClient(inner)

    with pytest.raises(RuntimeError):
        wrapper.harvest(verb="ListRecords", metadataPrefix="oai_dc")

    assert delays == [
        client.HARVEST_PAGE_RETRY_INITIAL_S * (2 ** index)
        for index in range(client.HARVEST_PAGE_ATTEMPTS - 1)
    ]

